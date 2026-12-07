#!/usr/bin/env python3
"""CLI controller for Gemini Bridge v2 (usable by human, AGY, and DSH)."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path
from typing import Any

from bridge_common import (
    DEFAULT_BUS_DIR,
    compute_next_id,
    ensure_bus_dirs,
    estimate_ide_context_tokens,
    load_config,
    mirror_to_drive,
)
import pack_context


WINDOWS_TASK_NAME = "GeminiBridgeDaemon"
_DIRECT_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _urlopen_daemon(cfg: dict[str, Any], req_or_url: str | urllib.request.Request, timeout: float):
    """Bypass HTTP_PROXY/system proxy for loopback daemon connections (prevents Clash/v2rayN interception)."""
    host = str(cfg.get("host") or "127.0.0.1").strip().lower()
    if host in {"127.0.0.1", "localhost", "::1", "[::1]"}:
        return _DIRECT_OPENER.open(req_or_url, timeout=timeout)
    return urllib.request.urlopen(req_or_url, timeout=timeout)


def _daemon_alive(cfg: dict[str, Any]) -> bool:
    url = f"http://{cfg['host']}:{cfg['port']}/api/ping"
    try:
        with _urlopen_daemon(cfg, url, timeout=1.5) as resp:
            return resp.status == 200
    except Exception:
        return False


def _resolve_daemon_python() -> str:
    """Prefer pythonw.exe on Windows for windowless background daemon execution."""
    exe = Path(sys.executable)
    if os.name == "nt":
        pyw = exe.with_name("pythonw.exe")
        if pyw.is_file():
            return str(pyw)
    return str(exe)


def _query_windows_task(task_name: str = WINDOWS_TASK_NAME) -> dict[str, Any]:
    """Query Windows Scheduled Task metadata via schtasks /XML (fast, no elevation needed)."""
    if os.name != "nt":
        return {"supported": False, "installed": False, "task_name": task_name}
    try:
        res = subprocess.run(
            ["schtasks", "/Query", "/TN", task_name, "/XML"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
        )
    except Exception as exc:
        return {"supported": True, "installed": False, "task_name": task_name, "error": str(exc)}
    if res.returncode != 0 or not (res.stdout or "").strip():
        return {"supported": True, "installed": False, "task_name": task_name}
    command = ""
    arguments = ""
    try:
        root = ET.fromstring(res.stdout.lstrip("\ufeff").strip())
        for elem in root.iter():
            tag = elem.tag.rsplit("}", 1)[-1]
            if tag == "Command" and elem.text and not command:
                command = elem.text.strip()
            elif tag == "Arguments" and elem.text and not arguments:
                arguments = elem.text.strip()
    except Exception:
        pass
    return {
        "supported": True,
        "installed": True,
        "task_name": task_name,
        "command": command,
        "arguments": arguments,
    }


def _windows_task_matches(bus_dir: Path, daemon_py: Path, task_info: dict[str, Any] | None = None) -> bool:
    """True only if the registered Windows Scheduled Task targets this exact daemon script and bus_dir."""
    info = task_info if task_info is not None else _query_windows_task()
    if not info.get("installed"):
        return False
    args_norm = os.path.normcase(str(info.get("arguments") or "")).replace("/", "\\")
    daemon_norm = os.path.normcase(str(daemon_py.resolve())).replace("/", "\\")
    bus_norm = os.path.normcase(str(bus_dir.resolve())).replace("/", "\\")
    return daemon_norm in args_norm and bus_norm in args_norm


def _start_via_windows_task(bus_dir: Path, daemon_py: Path) -> bool:
    if os.name != "nt" or os.environ.get("GEMINI_BRIDGE_NO_SCHTASKS") == "1":
        return False
    if not _windows_task_matches(bus_dir, daemon_py):
        return False
    try:
        res = subprocess.run(
            ["schtasks", "/Run", "/TN", WINDOWS_TASK_NAME],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
        )
        return res.returncode == 0
    except Exception:
        return False


def cmd_autostart(action: str, bus_dir: Path, cfg: dict[str, Any]) -> int:
    if os.name != "nt":
        print(json.dumps({"ok": False, "error": "Windows Task Scheduler autostart is only supported on Windows"}, ensure_ascii=False))
        return 1
    daemon_py = Path(__file__).resolve().parent / "bridge_daemon.py"
    bus_resolved = bus_dir.resolve()
    py_exe = _resolve_daemon_python()
    ps_exe = shutil.which("pwsh") or "powershell"

    if action == "status":
        info = _query_windows_task()
        info["matches_current"] = _windows_task_matches(bus_resolved, daemon_py, info)
        info["daemon_alive"] = _daemon_alive(cfg)
        info["expected_command"] = py_exe
        info["expected_arguments"] = f'"{daemon_py}" --bus "{bus_resolved}"'
        info["ok"] = True
        print(json.dumps(info, ensure_ascii=False, indent=2))
        return 0

    if action == "uninstall":
        res = subprocess.run(
            ["schtasks", "/Delete", "/TN", WINDOWS_TASK_NAME, "/F"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
        )
        existed = res.returncode == 0
        print(json.dumps({
            "ok": True,
            "task_name": WINDOWS_TASK_NAME,
            "removed": existed,
            "note": "已移除开机自启计划任务" if existed else "未找到已注册的计划任务",
        }, ensure_ascii=False, indent=2))
        return 0

    if action == "install":
        def _ps_sq(val: str) -> str:
            return val.replace("'", "''")

        task_args = f'"{daemon_py}" --bus "{bus_resolved}"'
        ps_script = (
            "$ErrorActionPreference = 'Stop'; "
            f"$action = New-ScheduledTaskAction -Execute '{_ps_sq(py_exe)}' -Argument '{_ps_sq(task_args)}' -WorkingDirectory '{_ps_sq(str(daemon_py.parent))}'; "
            "$trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME; "
            "$principal = New-ScheduledTaskPrincipal -UserId ([Security.Principal.WindowsIdentity]::GetCurrent().Name) -LogonType Interactive -RunLevel Limited; "
            "$settings = New-ScheduledTaskSettingsSet "
            "-AllowStartIfOnBatteries -DontStopIfGoingOnBatteries "
            "-StartWhenAvailable -MultipleInstances IgnoreNew "
            "-ExecutionTimeLimit ([TimeSpan]::Zero) "
            "-RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1); "
            f"Register-ScheduledTask -TaskName '{_ps_sq(WINDOWS_TASK_NAME)}' "
            "-Action $action -Trigger $trigger -Principal $principal -Settings $settings "
            "-Description 'Gemini Bridge v2 local auto-relay daemon (127.0.0.1:18765)' -Force | Out-Null"
        )
        res = subprocess.run(
            [ps_exe, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", ps_script],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
        )
        if res.returncode != 0:
            err = (res.stderr or res.stdout or "").strip()
            print(json.dumps({"ok": False, "task_name": WINDOWS_TASK_NAME, "error": err}, ensure_ascii=False, indent=2))
            return 1
        info = _query_windows_task()
        info["ok"] = True
        info["matches_current"] = _windows_task_matches(bus_resolved, daemon_py, info)
        print(json.dumps(info, ensure_ascii=False, indent=2))
        return 0

    return 1


def _ensure_daemon_up(bus_dir: Path, cfg: dict[str, Any]) -> bool:
    """Start bridge_daemon.py detached in background if not already listening.

    On Windows, prefers launching via the registered Windows Scheduled Task (`GeminiBridgeDaemon`)
    when it matches this bus_dir/script so the daemon runs in Task Scheduler's lifecycle and
    cannot be terminated when a short-lived caller Job Object closes.
    """
    if _daemon_alive(cfg):
        return False
    daemon_py = Path(__file__).resolve().parent / "bridge_daemon.py"
    logs_dir = bus_dir / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)

    launched_via_task = _start_via_windows_task(bus_dir, daemon_py)
    if not launched_via_task:
        py_exe = _resolve_daemon_python()
        out_f = (logs_dir / "stdout.log").open("ab")
        err_f = (logs_dir / "stderr.log").open("ab")
        try:
            if os.name == "nt":
                # Do NOT combine CREATE_NO_WINDOW with DETACHED_PROCESS (mutually exclusive Win32 flags).
                base_flags = (
                    getattr(subprocess, "CREATE_NO_WINDOW", 0)
                    | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                )
                breakaway = getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0x01000000)
                try:
                    subprocess.Popen(
                        [py_exe, str(daemon_py), "--bus", str(bus_dir)],
                        stdout=out_f,
                        stderr=err_f,
                        stdin=subprocess.DEVNULL,
                        creationflags=base_flags | breakaway,
                        close_fds=True,
                    )
                except OSError:
                    subprocess.Popen(
                        [py_exe, str(daemon_py), "--bus", str(bus_dir)],
                        stdout=out_f,
                        stderr=err_f,
                        stdin=subprocess.DEVNULL,
                        creationflags=base_flags,
                        close_fds=True,
                    )
            else:
                subprocess.Popen(
                    [py_exe, str(daemon_py), "--bus", str(bus_dir)],
                    stdout=out_f,
                    stderr=err_f,
                    stdin=subprocess.DEVNULL,
                    start_new_session=True,
                    close_fds=True,
                )
        finally:
            out_f.close()
            err_f.close()

    deadline = time.time() + 6.0
    while time.time() < deadline:
        if _daemon_alive(cfg):
            return True
        time.sleep(0.25)
    raise RuntimeError(f"守护进程启动超时，请检查 {logs_dir / 'stderr.log'}")


def _api(cfg: dict[str, Any], method: str, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
    url = f"http://{cfg['host']}:{cfg['port']}{path}"
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    headers = {"X-Bridge-Token": cfg["token"]}
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with _urlopen_daemon(cfg, req, timeout=8) as resp:
            return json.loads(resp.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"HTTP {exc.code}: {err_body}") from exc
    except Exception as exc:
        raise RuntimeError(f"无法连接本地守护进程 ({url}): {exc}。请先运行 start_bridge.ps1") from exc


def _sync_agy_session(cfg: dict[str, Any]) -> None:
    """If invoked from inside an Antigravity IDE turn, push live LS address & CSRF token to daemon memory."""
    addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
    csrf = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
    proj = os.environ.get("ANTIGRAVITY_PROJECT_ID", "").strip()
    if not addr or not csrf:
        return
    try:
        _api(cfg, "POST", "/api/ctl/agy-session", {"ls_address": addr, "csrf_token": csrf, "project_id": proj})
    except Exception:
        pass


def cmd_send(args: argparse.Namespace, bus_dir: Path, cfg: dict[str, Any]) -> int:
    attachments: list[str] = []
    target_dir = ""

    if args.target:
        target = args.target.resolve()
        target_dir = str(target.parent if target.is_file() else target)
        base_label = args.name.strip() or (target.stem if target.is_file() else target.name) or "workspace"
        out_snap = bus_dir / "03-context_snapshots" / f"{base_label}_snapshot.md"
        pack_context.pack(target, out_snap, args.include, 120, 1500, 200)
        mirror_to_drive(out_snap, bus_dir, cfg)
        attachments.append(str(out_snap))

    if args.handoff:
        hid = compute_next_id(bus_dir)
        handoff_file = bus_dir / "02-outbox_from_agy" / f"{hid}-handoff.md"
        handoff_file.write_text(
            f"# {hid} 本地交接单\n\n- **时间**：{datetime.now().isoformat(timespec='seconds')}\n"
            + (f"- **目标目录**：`{target_dir}`\n" if target_dir else "")
            + f"\n{args.handoff.strip()}\n",
            encoding="utf-8",
        )
        mirror_to_drive(handoff_file, bus_dir, cfg)
        attachments.append(str(handoff_file))

    for att in args.attach:
        p = att.resolve()
        if not p.is_file():
            print(f"[WARN] Attachment not found, skipped: {p}", file=sys.stderr)
            continue
        if str(p) not in attachments:
            attachments.append(str(p))

    prompt = (args.message or "").strip()
    if not prompt:
        names = ", ".join(f"`{Path(a).name}`" for a in attachments) or "（无附件）"
        prompt = (
            f"[BRIDGE AUTO] 已上传上下文与数据：{names}。\n"
            "请按 agy-bridge v2.2 规划先行协议分析问题并输出精炼 `[[[BRIDGE_TASK]]]`（`type: PLAN`，只汇报问题清单、涉及文件与逐文件修改方案及验收命令，不要吐整文件源码或 apply.py 脚本；如需更多本机文件输出 `[[[BRIDGE_FETCH]]]`；已完成输出 `[[[BRIDGE_DONE]]]`），末尾独占一行附 `[[[BRIDGE_END]]]`。"
        )
    elif "BRIDGE_END" not in prompt:
        prompt += "\n\n（请按 agy-bridge v2.2 规划先行协议只汇报问题与逐文件修改方案，不要输出整文件源码或 apply.py，用 `[[[BRIDGE_TASK]]]` / `[[[BRIDGE_FETCH]]]` / `[[[BRIDGE_DONE]]]` 回复并以独占一行 `[[[BRIDGE_END]]]` 结尾。）"

    payload = {
        "prompt": prompt,
        "attachments": attachments,
        "source": "bridge_ctl",
        "executor": args.executor or cfg.get("default_executor", "agy"),
        "target_dir": target_dir,
        "reset_round": not args.keep_round,
        "new_chat": bool(args.new_chat),
    }
    if not args.no_autostart:
        try:
            started = _ensure_daemon_up(bus_dir, cfg)
            if started:
                print("[AUTO-BOOT] Gemini Bridge v2 守护进程已自动后台启动", file=sys.stderr)
        except Exception as exc:
            print(f"[WARN] 自动启动守护进程失败: {exc}", file=sys.stderr)
    try:
        _sync_agy_session(cfg)
        res = _api(cfg, "POST", "/api/ctl/enqueue", payload)
        try:
            st = _api(cfg, "GET", "/api/ctl/status")
            mode = st.get("agy_dispatch_mode", "cli")
            res["agy_dispatch_mode"] = mode
            bt = st.get("bound_tab") or {}
            if not bt.get("tabId"):
                print("[WARN] 尚未在 Edge/Chrome 扩展中绑定 Gemini 标签页，作业已在队列等待！", file=sys.stderr)
            if (
                mode == "ide"
                and st.get("ide_dedicated_window", True)
                and not args.in_current_window
                and not args.keep_round
                and (args.executor or cfg.get("default_executor", "agy")) == "agy"
            ):
                try:
                    wres = _api(
                        cfg,
                        "POST",
                        "/api/ctl/ide-launch-worker",
                        {
                            "target_dir": target_dir,
                            "completion_seq": res.get("completion_seq", 0),
                            "reason": "send_new_chain",
                            "caller_conversation_id": (os.environ.get("ANTIGRAVITY_CONVERSATION_ID") or "").strip(),
                        },
                    )
                    res["ide_worker_conv_id"] = wres.get("conversation_id", "")
                except RuntimeError as wexc:
                    res["ide_worker_conv_id"] = ""
                    res["ide_worker_error"] = str(wexc)
                    print(f"[WARN] 自动开启专属 IDE 执行窗失败（将退回当前窗口 wait-event）: {wexc}", file=sys.stderr)
        except Exception:
            pass
        print(json.dumps(res, ensure_ascii=False, indent=2))
        if args.wait:
            return _wait_until_settled(
                cfg,
                args.wait_timeout,
                since_seq=res.get("completion_seq"),
            )
        return 0
    except RuntimeError as exc:
        if args.offline_queue:
            job_id = f"{compute_next_id(bus_dir)}-{datetime.now().strftime('%H%M%S')}"
            payload["job_id"] = job_id
            payload["created_at"] = datetime.now().isoformat(timespec="seconds")
            dest = bus_dir / "04-web_queue" / "pending" / f"{job_id}.json"
            dest.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            print(f"[QUEUED OFFLINE] {dest}")
            return 0
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1


def _wait_until_settled(
    cfg: dict[str, Any],
    timeout_sec: int,
    since_seq: int | None = None,
    poll_interval: float = 2.0,
    stop_on_ide_ready: bool = False,
    ignore_pause: bool = False,
) -> int:
    """Wait until the auto-relay loop emits a new completion/pause event, IDE ready task, or settles cleanly."""
    deadline = time.time() + max(5, timeout_sec)
    last_sig = ""
    consecutive_errors = 0
    seen_active = False
    idle_streak = 0

    def _summarize(st: dict[str, Any], outcome: str) -> dict[str, Any]:
        return {
            "ok": outcome in {"done", "round_limit", "settled_idle", "ready_for_ide", "superseded"},
            "outcome": outcome,
            "status": st.get("status"),
            "agy_dispatch_mode": st.get("agy_dispatch_mode", "cli"),
            "paused": st.get("paused"),
            "pause_reason": st.get("pause_reason", ""),
            "current_round": st.get("current_round"),
            "max_rounds": st.get("max_rounds"),
            "last_task_id": st.get("last_task_id", ""),
            "completion_seq": st.get("completion_seq", 0),
            "last_completion": st.get("last_completion"),
            "ide_pending_task": st.get("ide_pending_task"),
            "pending_approval": st.get("pending_approval"),
        }

    baseline_seq = since_seq
    worker_conv_id = (os.environ.get("ANTIGRAVITY_CONVERSATION_ID") or "").strip() if ignore_pause else ""
    status_path = f"/api/ctl/status?worker_conv={worker_conv_id}" if worker_conv_id else "/api/ctl/status"
    if baseline_seq is None:
        try:
            init_st = _api(cfg, "GET", status_path)
            baseline_seq = int(init_st.get("completion_seq") or 0)
            active_cid = str(init_st.get("ide_active_conv_id") or "").strip()
            if worker_conv_id and active_cid and active_cid != worker_conv_id:
                print(json.dumps(_summarize(init_st, "superseded"), ensure_ascii=False, indent=2))
                return 0
            if stop_on_ide_ready and init_st.get("status") == "READY_FOR_IDE" and init_st.get("ide_pending_task"):
                print(json.dumps(_summarize(init_st, "ready_for_ide"), ensure_ascii=False, indent=2))
                return 10
            if init_st.get("status") == "STOPPED":
                print(json.dumps(_summarize(init_st, "stopped"), ensure_ascii=False, indent=2))
                return 2
            if not ignore_pause and init_st.get("status") == "PAUSED_HUMAN":
                print(json.dumps(_summarize(init_st, "paused_human"), ensure_ascii=False, indent=2))
                return 2
        except RuntimeError as exc:
            print(f"[ERROR] 无法连接守护进程: {exc}", file=sys.stderr)
            return 1

    start_ts = time.time()
    while time.time() < deadline:
        try:
            st = _api(cfg, "GET", status_path)
            consecutive_errors = 0
        except RuntimeError as exc:
            consecutive_errors += 1
            if consecutive_errors >= 5:
                print(f"[ERROR] 守护进程连续 {consecutive_errors} 次失联: {exc}", file=sys.stderr)
                return 1
            time.sleep(max(1.0, poll_interval))
            continue

        active_cid = str(st.get("ide_active_conv_id") or "").strip()
        if worker_conv_id and active_cid and active_cid != worker_conv_id:
            print(json.dumps(_summarize(st, "superseded"), ensure_ascii=False, indent=2))
            return 0

        cur_seq = int(st.get("completion_seq") or 0)
        cur_status = str(st.get("status") or "")
        is_busy = (
            cur_status != "IDLE"
            or int(st.get("pending_web_jobs") or 0) > 0
            or int(st.get("inflight_web_jobs") or 0) > 0
            or int(st.get("inbox_count") or 0) > 0
            or bool(st.get("active_job"))
            or bool(st.get("deferred_after_rollover"))
            or bool(st.get("executing_task"))
            or bool(st.get("ide_pending_task"))
        )
        if is_busy:
            seen_active = True
            idle_streak = 0

        sig = (
            f"{st.get('status')}|r={st.get('current_round')}|p={st.get('pending_web_jobs')}"
            f"|inf={st.get('inflight_web_jobs')}|in={st.get('inbox_count')}|seq={cur_seq}"
        )
        if sig != last_sig:
            print(f"[WAIT] {sig} {st.get('pause_reason', '')}".strip(), file=sys.stderr, flush=True)
            last_sig = sig

        # IDE-loop trigger: audited task is ready for the active IDE conversation to claim & execute
        if stop_on_ide_ready and cur_status == "READY_FOR_IDE" and st.get("ide_pending_task"):
            print(json.dumps(_summarize(st, "ready_for_ide"), ensure_ascii=False, indent=2))
            return 10

        # Primary trigger: daemon emitted a new terminal/pause completion event after since_seq
        if cur_seq > baseline_seq:
            comp = st.get("last_completion") or {}
            kind = str(comp.get("kind") or "done")
            if ignore_pause and kind not in {"done", "round_limit"} and cur_status != "STOPPED":
                # Dedicated IDE worker stays alive across temporary PAUSED_HUMAN (e.g. approval/retry)
                # so once user clicks Approve/Resume, the SAME window claims the next round with warm KV cache.
                baseline_seq = cur_seq
                print(
                    f"[WAIT] Worker staying alive across temporary {cur_status} (seq={cur_seq}); waiting for resume/approve...",
                    file=sys.stderr,
                    flush=True,
                )
            else:
                code = 0 if kind in {"done", "round_limit"} else 2
                print(json.dumps(_summarize(st, kind), ensure_ascii=False, indent=2))
                return code

        if cur_status == "STOPPED":
            print(json.dumps(_summarize(st, "stopped"), ensure_ascii=False, indent=2))
            return 2
        if not ignore_pause and cur_status == "PAUSED_HUMAN":
            print(json.dumps(_summarize(st, "paused_human"), ensure_ascii=False, indent=2))
            return 2

        # Fallback: once we saw real activity and everything drained cleanly for at least 3 consecutive polls
        if not is_busy:
            idle_streak += 1
            if seen_active and idle_streak >= 3:
                print(json.dumps(_summarize(st, "settled_idle"), ensure_ascii=False, indent=2))
                return 0
            if since_seq is None and not seen_active and (time.time() - start_ts) >= 4.0 and idle_streak >= 3:
                print(json.dumps(_summarize(st, "settled_idle"), ensure_ascii=False, indent=2))
                return 0

        time.sleep(max(0.2, poll_interval))

    print(f"[TIMEOUT] 等待超过 {timeout_sec}s 仍在进行中", file=sys.stderr)
    return 124


def _pid_is_bridge_daemon(pid: int) -> bool:
    """Verify that the OS process for `pid` actually runs bridge_daemon.py before force-killing."""
    if pid <= 0:
        return False
    try:
        if os.name == "nt":
            ps_cmd = (
                f"(Get-CimInstance Win32_Process -Filter 'ProcessId = {pid}' "
                f"-ErrorAction SilentlyContinue).CommandLine"
            )
            ps_exe = shutil.which("pwsh") or "powershell"
            res = subprocess.run(
                [ps_exe, "-NoProfile", "-NonInteractive", "-Command", ps_cmd],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=5,
            )
            cmdline = (res.stdout or "").lower()
            return "bridge_daemon.py" in cmdline
        proc_cmd = Path(f"/proc/{pid}/cmdline")
        if proc_cmd.is_file():
            return "bridge_daemon.py" in proc_cmd.read_text(encoding="utf-8", errors="replace").lower()
        res = subprocess.run(["ps", "-p", str(pid), "-o", "args="], capture_output=True, text=True, timeout=5)
        return "bridge_daemon.py" in (res.stdout or "").lower()
    except Exception:
        return False


def cmd_down(bus_dir: Path, cfg: dict[str, Any]) -> int:
    pid_file = bus_dir / "daemon.pid"
    graceful_pid: Any = None
    if _daemon_alive(cfg):
        try:
            resp = _api(cfg, "POST", "/api/ctl/shutdown", {})
            graceful_pid = resp.get("pid")
        except Exception:
            graceful_pid = None
        deadline = time.time() + 3.0
        while time.time() < deadline:
            if not _daemon_alive(cfg):
                print(json.dumps({"ok": True, "method": "graceful_shutdown", "stopped_pid": graceful_pid}, ensure_ascii=False))
                return 0
            time.sleep(0.15)

    if pid_file.is_file():
        pid_str = pid_file.read_text(encoding="utf-8", errors="replace").strip()
        if pid_str.isdigit() and _pid_is_bridge_daemon(int(pid_str)):
            if os.name == "nt":
                subprocess.run(["taskkill", "/T", "/F", "/PID", pid_str], capture_output=True)
            else:
                try:
                    import signal
                    os.kill(int(pid_str), signal.SIGTERM)
                except OSError:
                    pass
            pid_file.unlink(missing_ok=True)
            print(json.dumps({"ok": True, "method": "force_kill", "stopped_pid": pid_str}, ensure_ascii=False))
            return 0
        pid_file.unlink(missing_ok=True)
        print(json.dumps({
            "ok": True,
            "method": "stale_pid_ignored",
            "stopped_pid": None,
            "note": f"PID {pid_str} does not match bridge_daemon.py; skipped kill",
        }, ensure_ascii=False))
        return 0

    print(json.dumps({"ok": True, "stopped_pid": None, "note": "daemon not running"}, ensure_ascii=False))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Gemini Bridge v2 CLI controller")
    parser.add_argument("--bus", type=Path, default=DEFAULT_BUS_DIR)
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_send = sub.add_parser("send", help="Pack context / attach files and auto-send to Web Gemini")
    p_send.add_argument("--target", type=Path, default=None, help="Optional dir/file to pack as snapshot")
    p_send.add_argument("--name", type=str, default="", help="Optional snapshot name prefix")
    p_send.add_argument("--include", nargs="*", default=[], help="Optional relative subpaths for snapshot")
    p_send.add_argument("--attach", nargs="*", type=Path, default=[], help="Extra files (.csv/.xlsx/.pdf/.png/receipt)")
    p_send.add_argument("--handoff", type=str, default="", help="Optional handoff note to write into 02-outbox_from_agy")
    p_send.add_argument("--message", "-m", type=str, default="", help="Prompt message sent to Web Gemini")
    p_send.add_argument("--executor", choices=["agy", "dsh"], default="", help="Override local executor for this chain")
    p_send.add_argument("--keep-round", action="store_true", help="Do not reset round counter")
    p_send.add_argument("--offline-queue", action="store_true", help="Write to pending queue if daemon is offline")
    p_send.add_argument("--no-autostart", action="store_true", help="Do not auto-start daemon if offline")
    p_send.add_argument("--new-chat", action="store_true", help="Open a fresh Gemini chat before sending")
    p_send.add_argument("--in-current-window", action="store_true", help="In IDE mode, run loop in current conversation instead of launching a dedicated worker window")
    p_send.add_argument("--wait", action="store_true", help="Block until auto-relay chain finishes or pauses")
    p_send.add_argument("--wait-timeout", type=int, default=600, help="Timeout seconds for --wait")

    sub.add_parser("up", help="Ensure daemon is running in background and print live status")
    sub.add_parser("down", help="Stop background daemon cleanly")
    p_auto = sub.add_parser("autostart", help="Install, uninstall, or inspect Windows logon Scheduled Task persistence")
    p_auto.add_argument("action", choices=["install", "uninstall", "status"])
    sub.add_parser("status", help="Show live daemon & extension status")
    p_wait = sub.add_parser("wait", help="Wait until the current bridge chain completes or pauses for human")
    p_wait.add_argument("--since-seq", type=int, default=None, help="Completion sequence number returned by send")
    p_wait.add_argument("--timeout", type=int, default=1800, help="Max seconds to wait (default 1800)")
    p_wait.add_argument("--poll", type=float, default=2.0, help="Poll interval seconds (default 2.0)")

    p_wev = sub.add_parser("wait-event", help="Wait for READY_FOR_IDE task (exit 10), DONE (exit 0), or PAUSED/STOPPED (exit 2)")
    p_wev.add_argument("--since-seq", type=int, default=None, help="Completion sequence baseline")
    p_wev.add_argument("--timeout", type=int, default=1800, help="Max seconds to wait (default 1800)")
    p_wev.add_argument("--poll", type=float, default=1.5, help="Poll interval seconds (default 1.5)")
    p_wev.add_argument("--worker", action="store_true", help="Dedicated IDE worker mode: stay alive across temporary PAUSED_HUMAN until resume/done/stop")

    p_claim = sub.add_parser("ide-claim", help="Claim the current READY_FOR_IDE task in this IDE conversation")
    p_claim.add_argument("task_id", nargs="?", default="", help="Optional task ID to verify")
    p_claim.add_argument("--conversation-id", default="", help="Override ANTIGRAVITY_CONVERSATION_ID")

    p_sub = sub.add_parser("ide-submit", help="Submit finished IDE task receipt, refresh snapshot, and auto-handoff if window near budget")
    p_sub.add_argument("task_id", nargs="?", default="", help="Task ID that was just executed")
    p_sub.add_argument("--status", choices=["COMPLETED", "PARTIAL", "FAILED", "BLOCKED", ""], default="", help="Optional explicit status")
    p_sub.add_argument("--receipt", default="", help="Optional receipt file path")
    p_sub.add_argument("--conversation-id", default="", help="Override ANTIGRAVITY_CONVERSATION_ID")
    p_sub.add_argument("--est-tokens", type=int, default=0, help="Override estimated net IDE tokens")
    p_sub.add_argument("--no-handoff", action="store_true", help="Disable automatic A1->A2 relay conversation creation")

    p_mode = sub.add_parser("mode", help="Switch AGY execution mode: ide (in-session IDE loop) or cli (background cache CLI)")
    p_mode.add_argument("value", choices=["cli", "ide"])
    sub.add_parser("watch", help="Open live color-coded monitor terminal window")
    p_roll = sub.add_parser("rollover", help="Compress current web session via BRIDGE_HANDOFF and open fresh chat")
    p_roll.add_argument("--message", "-m", default="", help="Optional instruction to run immediately in the new chat")
    sub.add_parser("token", help="Print local pairing token & endpoint")

    p_pause = sub.add_parser("pause", help="Pause automated dispatch")
    p_pause.add_argument("--reason", default="CLI 手动暂停")

    p_resume = sub.add_parser("resume", help="Resume automated dispatch")
    p_resume.add_argument("--reset-round", action="store_true")

    sub.add_parser("stop", help="Emergency stop & clear pending web queue")
    sub.add_parser("approve", help="Approve the currently blocked high-risk task")

    p_reject = sub.add_parser("reject", help="Reject & archive the currently blocked task")
    p_reject.add_argument("--reason", default="CLI 驳回")

    sub.add_parser("reset-rounds", help="Reset automatic loop round counter")
    sub.add_parser("reset-local", help="Clear cached local AGY/DSH sessions so next task starts a fresh conversation")
    sub.add_parser("test-web", help="Send a harmless connectivity ping to the bound Web Gemini tab")

    args = parser.parse_args()
    bus_dir = ensure_bus_dirs(args.bus)
    cfg = load_config(bus_dir)

    if args.cmd == "token":
        print(json.dumps({
            "endpoint": f"http://{cfg['host']}:{cfg['port']}",
            "token": cfg["token"],
            "bus_dir": str(bus_dir),
        }, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "up":
        try:
            just_started = _ensure_daemon_up(bus_dir, cfg)
            st = _api(cfg, "GET", "/api/ctl/status")
            st["just_started"] = just_started
            st["endpoint"] = f"http://{cfg['host']}:{cfg['port']}"
            print(json.dumps(st, ensure_ascii=False, indent=2))
            return 0
        except Exception as exc:
            print(f"[ERROR] {exc}", file=sys.stderr)
            return 1

    if args.cmd == "down":
        return cmd_down(bus_dir, cfg)

    if args.cmd == "autostart":
        return cmd_autostart(args.action, bus_dir, cfg)

    if args.cmd == "watch":
        watch_ps1 = Path(__file__).resolve().parent / "watch_bridge.ps1"
        ps_exe = shutil.which("pwsh") or "powershell"
        subprocess.Popen(
            [ps_exe, "-NoProfile", "-ExecutionPolicy", "Bypass", "-NoExit", "-File", str(watch_ps1), "-BusDir", str(bus_dir)],
            creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0),
        )
        print(json.dumps({"ok": True, "opened": str(watch_ps1)}, ensure_ascii=False))
        return 0

    if args.cmd == "send":
        return cmd_send(args, bus_dir, cfg)

    if args.cmd == "wait":
        return _wait_until_settled(cfg, args.timeout, since_seq=args.since_seq, poll_interval=args.poll, stop_on_ide_ready=False)

    if args.cmd == "wait-event":
        return _wait_until_settled(
            cfg,
            args.timeout,
            since_seq=args.since_seq,
            poll_interval=args.poll,
            stop_on_ide_ready=True,
            ignore_pause=bool(args.worker),
        )

    try:
        _sync_agy_session(cfg)
        if args.cmd == "status":
            res = _api(cfg, "GET", "/api/ctl/status")
        elif args.cmd == "ide-claim":
            cid = (args.conversation_id or os.environ.get("ANTIGRAVITY_CONVERSATION_ID") or "").strip()
            res = _api(cfg, "POST", "/api/ctl/ide-claim", {"task_id": args.task_id, "conversation_id": cid})
        elif args.cmd == "ide-submit":
            cid = (args.conversation_id or os.environ.get("ANTIGRAVITY_CONVERSATION_ID") or "").strip()
            est_tok = int(args.est_tokens or 0)
            if est_tok <= 0 and cid:
                ctx_info = estimate_ide_context_tokens(cid)
                est_tok = int(ctx_info.get("est_tokens") or 0)
            res = _api(
                cfg,
                "POST",
                "/api/ctl/ide-submit",
                {
                    "task_id": args.task_id,
                    "status": args.status,
                    "conversation_id": cid,
                    "est_tokens": est_tok,
                    "receipt_path": args.receipt,
                    "auto_handoff": not args.no_handoff,
                },
            )
        elif args.cmd == "mode":
            res = _api(cfg, "POST", "/api/ctl/config", {"agy_dispatch_mode": args.value})
        elif args.cmd == "pause":
            res = _api(cfg, "POST", "/api/ctl/pause", {"reason": args.reason})
        elif args.cmd == "resume":
            res = _api(cfg, "POST", "/api/ctl/resume", {"reset_round": args.reset_round})
        elif args.cmd == "stop":
            res = _api(cfg, "POST", "/api/ctl/stop", {})
        elif args.cmd == "approve":
            res = _api(cfg, "POST", "/api/ctl/approve", {})
        elif args.cmd == "reject":
            res = _api(cfg, "POST", "/api/ctl/reject", {"reason": args.reason})
        elif args.cmd == "reset-rounds":
            res = _api(cfg, "POST", "/api/ctl/reset-rounds", {})
        elif args.cmd == "reset-local":
            res = _api(cfg, "POST", "/api/ctl/reset-local", {})
        elif args.cmd == "rollover":
            res = _api(cfg, "POST", "/api/ctl/rollover", {"prompt": args.message, "reason": "cli_manual"})
        elif args.cmd == "test-web":
            res = _api(cfg, "POST", "/api/ctl/enqueue", {
                "prompt": "[BRIDGE TEST] 连通性测试：请直接回复 `BRIDGE_PONG` 并在末尾附上 `[[[BRIDGE_END]]]`，不要下发任务单。",
                "attachments": [],
                "source": "test-web",
                "job_kind": "test",
                "reset_round": False,
            })
        else:
            return 1
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    except RuntimeError as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
