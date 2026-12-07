#!/usr/bin/env python3
"""Local auto-relay daemon for Gemini Bridge v2 (Zero third-party deps, Python 3.13+).

Features:
- Pending -> Inflight -> Sent transactional web queue with crash/error auto-requeue
- Snapshot SHA-256 deduplication to triple single-session context longevity
- Proactive & reactive Context Rollover ([[[BRIDGE_HANDOFF]]] -> new_chat -> seamless resume)
- 0-token on-demand FETCH file fetcher with secret redaction
- Line-anchored protocol parser, static high-risk security gate, and AGY/DSH dynamic routing
"""

from __future__ import annotations

import argparse
import base64
import hmac
import json
import mimetypes
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import traceback
import urllib.request
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from bridge_common import (
    DEFAULT_BUS_DIR,
    atomic_write_text,
    audit_task_safety,
    compute_next_id,
    ensure_bus_dirs,
    load_config,
    mirror_to_drive,
    parse_web_reply,
    save_config,
    send_windows_toast,
    sha256_file,
)
import bridge_inbox
import pack_context

MAX_ATTACHMENTS_PER_JOB = 10
MAX_ATTACHMENT_BYTES = 25 * 1024 * 1024  # 25 MB safety cap
MAX_REQUEST_BODY_BYTES = 50 * 1024 * 1024  # 50 MB HTTP JSON cap
DEFAULT_MAX_LOG_BYTES = 5 * 1024 * 1024  # 5 MB daemon.log rotation threshold
HEARTBEAT_SAVE_INTERVAL_SEC = 15.0


class PayloadTooLargeError(Exception):
    """Raised when an incoming HTTP request exceeds MAX_REQUEST_BODY_BYTES."""


class BridgeHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    # On Windows, SO_REUSEADDR allows two processes to dual-bind the exact same port.
    # Disable it on Windows and enforce SO_EXCLUSIVEADDRUSE so only one daemon can listen.
    allow_reuse_address = os.name != "nt"

    def server_bind(self) -> None:
        if os.name == "nt" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            try:
                self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            except OSError:
                pass
        super().server_bind()

    def handle_error(self, request: Any, client_address: Any) -> None:
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionResetError, ConnectionAbortedError, BrokenPipeError, TimeoutError, socket.timeout)):
            return
        super().handle_error(request, client_address)


def _configure_headless_stdio(logs_dir: Path) -> None:
    """Ensure stdout/stderr are valid UTF-8 streams even under pythonw.exe (where stdio is None)."""
    try:
        logs_dir.mkdir(parents=True, exist_ok=True)
    except Exception:
        return
    if sys.stdout is None:
        try:
            sys.stdout = (logs_dir / "stdout.log").open("a", encoding="utf-8", errors="replace", buffering=1)
        except Exception:
            pass
    elif hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    if sys.stderr is None:
        try:
            sys.stderr = (logs_dir / "stderr.log").open("a", encoding="utf-8", errors="replace", buffering=1)
        except Exception:
            pass
    elif hasattr(sys.stderr, "reconfigure"):
        try:
            sys.stderr.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def _probe_existing_bridge_ping(host: str, port: int) -> dict[str, Any] | None:
    """Check if a Gemini Bridge daemon is already answering /api/ping on host:port (bypassing proxies)."""
    if port <= 0:
        return None
    url = f"http://{host}:{port}/api/ping"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(url, timeout=1.5) as resp:
            if resp.status == 200:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
                if isinstance(data, dict) and data.get("service") == "gemini-bridge-v2":
                    return data
    except Exception:
        pass
    return None


def remove_own_pid_file(pid_file: Path, expected_pid: int | str) -> bool:
    """Remove pid_file only when its content matches expected_pid."""
    try:
        if not pid_file.is_file():
            return False
        current = pid_file.read_text(encoding="utf-8", errors="replace").strip()
        if current == str(expected_pid):
            pid_file.unlink(missing_ok=True)
            return True
    except Exception:
        pass
    return False

COMPACT_PROTOCOL_HEADER = """[SYSTEM PROTOCOL · agy-bridge v2.2 · 规划先行模式]
请直接阅读本轮聊天附件完成排查、分析与修改规划，不调用 Google Drive。Windows 路径一律用正斜杠 `/`。
【重要输出铁律】：严禁输出整文件源码或 apply.py 字符串替换脚本！你只负责汇报问题根因、逐文件精确修改方案（写明文件路径、函数/位置、具体改动逻辑与边界条件）和验收命令，代码由本地 AGY/DSH 用原生编辑工具精准落地。
所有协议标签必须独占一行，回复最后一行必须独占一行输出 `[[[BRIDGE_END]]]`。按需四选一：
1) 下发本地修改规划单（默认）：
[[[BRIDGE_TASK]]]
```markdown
---
id: YYYYMMDD-NN
slug: short-slug
type: PLAN
executor: agy
auto_continue: true
requires_human: false
target_dir: D:/target_dir
verify_commands:
  - py -3 test.py
forbidden:
  - 禁止 git push
---
# 问题诊断与修改规划

## 变更文件清单
- `file_a.py` — 修复点1、修复点2
- `file_b.js` — 修复点3

## 逐文件精确修改方案
### 1. `file_a.py`
- 位置：`func_x()`
- 改动：...（必要时仅附 <=15 行关键片段，严禁吐整文件）

## 验收标准
- 运行 `verify_commands` 全部退出码 0
```
[[[/BRIDGE_TASK]]]
[[[BRIDGE_END]]]
2) 缺本机文件时零Token反查：`[[[BRIDGE_FETCH]]]` 写 `target_dir:`、`mode: attach|pack`、`paths:` 后接 `[[[/BRIDGE_FETCH]]]` + `[[[BRIDGE_END]]]`。
3) 收到 ROLLOVER 时输出 `[[[BRIDGE_HANDOFF]]]` 精炼摘要 `[[[/BRIDGE_HANDOFF]]]` + `[[[BRIDGE_END]]]`。
4) 全部完成时输出 `[[[BRIDGE_DONE]]]` 总结 `[[[/BRIDGE_DONE]]]` + `[[[BRIDGE_END]]]`。
5) 收到 `[BRIDGE TEST]` 时仅回复 `BRIDGE_PONG` 并在末尾独占一行输出 `[[[BRIDGE_END]]]`。
[END PROTOCOL]

"""


def _read_conv_last_model(conv_id: str, agy_home: Path) -> str:
    if not conv_id:
        return ""
    tp = agy_home / "brain" / conv_id / ".system_generated" / "logs" / "transcript.jsonl"
    if not tp.is_file():
        return ""
    try:
        for line in reversed(tp.read_text(encoding="utf-8", errors="ignore").splitlines()):
            if '"model"' not in line:
                continue
            try:
                m = json.loads(line).get("model")
                if isinstance(m, str) and m.strip():
                    return m.strip()
            except Exception:
                continue
    except Exception:
        pass
    return ""


def _read_agy_state_selected_model(agy_home: Path) -> str:
    state_pb = agy_home / "antigravity_state.pbtxt"
    if not state_pb.is_file():
        return ""
    try:
        m = re.search(
            r"^\s*last_selected_agent_model\s*:\s*([A-Za-z0-9_.-]+)",
            state_pb.read_text(encoding="utf-8", errors="ignore"),
            re.M,
        )
        if m:
            return m.group(1).strip()
    except Exception:
        pass
    return ""


def resolve_agy_ide_model(
    configured_model: str,
    *,
    caller_conv_id: str = "",
    prefer_global_state: bool = False,
    agy_home: Path | None = None,
) -> tuple[str, str]:
    """Resolve model for Antigravity CreateConversation.

    When configured_model is empty or one of ('auto', 'follow', 'inherit'),
    dynamically follows the user's selected Antigravity model without hardcoding.
    """
    raw = (configured_model or "").strip()
    if raw and raw.lower() not in {"auto", "follow", "inherit"}:
        return raw, "config"
    home = agy_home or (Path.home() / ".gemini" / "antigravity")
    if prefer_global_state:
        g_model = _read_agy_state_selected_model(home)
        if g_model:
            return g_model, "antigravity_state.pbtxt"
        c_model = _read_conv_last_model(caller_conv_id, home)
        if c_model:
            return c_model, f"conv:{caller_conv_id[:8]}"
    else:
        c_model = _read_conv_last_model(caller_conv_id, home)
        if c_model:
            return c_model, f"caller_conv:{caller_conv_id[:8]}"
        g_model = _read_agy_state_selected_model(home)
        if g_model:
            return g_model, "antigravity_state.pbtxt"
    return "pro", "fallback_default"


def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _resolve_executable(cmd_name: str) -> list[str]:
    """Resolve Windows .exe / .cmd / .ps1 cleanly for subprocess without shell=True."""
    resolved = shutil.which(cmd_name)
    if not resolved:
        return [cmd_name]
    low = resolved.lower()
    if low.endswith(".ps1"):
        ps_exe = shutil.which("pwsh") or "powershell"
        return [ps_exe, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", resolved]
    if low.endswith((".cmd", ".bat")):
        return ["cmd.exe", "/c", resolved]
    return [resolved]


class BridgeController:
    def __init__(self, bus_dir: Path) -> None:
        self.bus_dir = ensure_bus_dirs(bus_dir)
        self.cfg = load_config(self.bus_dir)
        self.lock = threading.RLock()
        self.stop_event = threading.Event()
        self.inbox_wake = threading.Event()
        self.state_path = self.bus_dir / "bridge_state.json"
        self.log_path = self.bus_dir / "logs" / "daemon.log"
        self.approved_tasks: set[str] = set()
        self.rejected_tasks: set[str] = set()
        self.last_web_send_ts: float = 0.0
        self.current_proc: subprocess.Popen[str] | None = None
        self._last_state_save_ts: float = 0.0
        # Live Antigravity IDE ConversationService session (kept in memory only; never written to config)
        self.agy_ls_address: str = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
        self.agy_csrf_token: str = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
        self.agy_project_id: str = os.environ.get("ANTIGRAVITY_PROJECT_ID", "").strip()
        self.ide_worker_heartbeats: dict[str, float] = {}
        self.state: dict[str, Any] = self._load_or_init_state()
        self._recover_inflight_jobs()
        self._save_state()

    def _default_state(self) -> dict[str, Any]:
        return {
            "status": "IDLE",
            "paused": False,
            "current_round": 0,
            "consecutive_failures": 0,
            "fetch_count_this_round": 0,
            "session_turns": 0,
            "session_est_chars": 0,
            "last_sent_snapshot_hashes": {},
            "completed_job_ids": [],
            "deferred_after_rollover": None,
            "project_sessions": {},
            "executing_task": None,
            "ide_pending_task": None,
            "ide_window_turns": 0,
            "ide_handoff_seq": 0,
            "ide_active_conv_id": "",
            "ide_active_target_dir": "",
            "ide_est_tokens": 0,
            "last_task_id": "",
            "last_target_dir": "",
            "active_job": None,
            "continuation_buffer": "",
            "continuation_count": 0,
            "pending_approval": None,
            "pause_reason": "",
            "bound_tab": None,
            "completion_seq": 0,
            "last_completion": None,
            "started_at": _now_iso(),
            "updated_at": _now_iso(),
            "recent_events": [],
        }

    def _load_or_init_state(self) -> dict[str, Any]:
        base = self._default_state()
        if self.state_path.exists():
            try:
                old = json.loads(self.state_path.read_text(encoding="utf-8"))
                if old.get("status") in {"EXECUTING", "WAITING_WEB", "READY_FOR_IDE"}:
                    old["status"] = "IDLE"
                    old["active_job"] = None
                    old["ide_pending_task"] = None
                    old["executing_task"] = None
                base.update(old)
            except Exception:
                pass
        base["started_at"] = _now_iso()
        return base

    def _save_state(self) -> None:
        self.state["updated_at"] = _now_iso()
        atomic_write_text(
            self.state_path,
            json.dumps(self.state, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        self._last_state_save_ts = time.monotonic()

    def _record_completion(
        self,
        kind: str,
        title: str,
        summary: str,
        task_id: str = "",
        level: str = "info",
        notify: bool = True,
    ) -> dict[str, Any]:
        with self.lock:
            seq = int(self.state.get("completion_seq", 0)) + 1
            entry = {
                "seq": seq,
                "ts": _now_iso(),
                "kind": kind,
                "title": title,
                "summary": (summary or "").strip()[:500],
                "task_id": task_id or self.state.get("last_task_id", ""),
            }
            self.state["completion_seq"] = seq
            self.state["last_completion"] = entry
            self._save_state()
        if notify and self.cfg.get("windows_toast", False):
            send_windows_toast(title, entry["summary"] or title, level=level, enabled=True)
        return entry

    def _rotate_log_if_needed(self) -> None:
        """Rotate daemon.log when size reaches max_log_bytes (default 5MB), keeping 2 archives (.1, .2)."""
        try:
            max_bytes = int(self.cfg.get("max_log_bytes", DEFAULT_MAX_LOG_BYTES))
            if max_bytes <= 0 or not self.log_path.is_file():
                return
            if self.log_path.stat().st_size < max_bytes:
                return
            log2 = self.log_path.with_name(f"{self.log_path.name}.2")
            log1 = self.log_path.with_name(f"{self.log_path.name}.1")
            if log2.exists():
                log2.unlink(missing_ok=True)
            if log1.exists():
                log1.replace(log2)
            self.log_path.replace(log1)
        except Exception:
            pass

    def log_event(self, level: str, message: str, extra: dict[str, Any] | None = None) -> None:
        ts = _now_iso()
        line = f"[{ts}] [{level}] {message}"
        if extra:
            line += " " + json.dumps(extra, ensure_ascii=False)
        try:
            print(line, flush=True)
        except Exception:
            pass
        with self.lock:
            try:
                self.log_path.parent.mkdir(parents=True, exist_ok=True)
                self._rotate_log_if_needed()
                with self.log_path.open("a", encoding="utf-8") as f:
                    f.write(line + "\n")
            except Exception:
                pass
            events: list[dict[str, Any]] = self.state.setdefault("recent_events", [])
            events.append({"ts": ts, "level": level, "message": message})
            if len(events) > 40:
                del events[:-40]
            self._save_state()

    def reload_config(self) -> None:
        with self.lock:
            self.cfg = load_config(self.bus_dir)

    # ── Queue management (pending -> inflight -> sent/failed) ───────────────

    def _pending_dir(self) -> Path:
        return self.bus_dir / "04-web_queue" / "pending"

    def _inflight_dir(self) -> Path:
        return self.bus_dir / "04-web_queue" / "inflight"

    def _sent_dir(self) -> Path:
        return self.bus_dir / "04-web_queue" / "sent"

    def _failed_dir(self) -> Path:
        return self.bus_dir / "04-web_queue" / "failed"

    def list_pending_jobs(self) -> list[Path]:
        pdir = self._pending_dir()
        if not pdir.exists():
            return []
        return sorted(p for p in pdir.glob("*.json") if p.is_file())

    def _recover_inflight_jobs(self) -> None:
        """On startup, requeue any jobs left in inflight/ if retry budget remains."""
        idir = self._inflight_dir()
        if not idir.exists():
            return
        max_retries = int(self.cfg.get("max_job_retries", 2))
        for f in sorted(idir.glob("*.json")):
            self._requeue_or_fail_inflight(f, max_retries, reason="daemon_restart_recovery")

    def _requeue_or_fail_inflight(self, inflight_file: Path, max_retries: int, reason: str) -> bool:
        if not inflight_file.is_file():
            return False
        try:
            job = json.loads(inflight_file.read_text(encoding="utf-8"))
        except Exception:
            shutil.move(str(inflight_file), str(self._failed_dir() / inflight_file.name))
            return False
        retries = int(job.get("retry_count", 0))
        if retries < max_retries:
            job["retry_count"] = retries + 1
            job["last_retry_reason"] = reason
            dest = self._pending_dir() / inflight_file.name
            dest.write_text(json.dumps(job, ensure_ascii=False, indent=2), encoding="utf-8")
            inflight_file.unlink(missing_ok=True)
            self.log_event("WARN", f"Requeued inflight job {job.get('job_id')} (retry {retries + 1}/{max_retries}, reason={reason})")
            return True
        shutil.move(str(inflight_file), str(self._failed_dir() / inflight_file.name))
        self.log_event("ERROR", f"Inflight job {job.get('job_id')} exceeded retries ({max_retries}); moved to failed/")
        return False

    def _finalize_inflight_job(self, job_id: str) -> None:
        if not job_id:
            return
        f = self._inflight_dir() / f"{job_id}.json"
        if f.is_file():
            shutil.move(str(f), str(self._sent_dir() / f.name))

    def enqueue_web_job(
        self,
        prompt: str,
        attachments: list[str] | None = None,
        source: str = "ctl",
        executor: str = "",
        reset_round: bool = False,
        target_dir: str = "",
        job_kind: str = "normal",
        new_chat: bool = False,
        new_chat_url: str = "",
    ) -> dict[str, Any]:
        with self.lock:
            if reset_round:
                self.state["current_round"] = 0
                self.state["consecutive_failures"] = 0
                self.state["fetch_count_this_round"] = 0
                if self.state["status"] in {"PAUSED_HUMAN", "STOPPED", "READY_FOR_IDE"}:
                    self.state["status"] = "IDLE"
                    self.state["paused"] = False
                    self.state["pause_reason"] = ""
                    self.state["pending_approval"] = None
                    self.state["ide_pending_task"] = None
            if target_dir:
                self.state["last_target_dir"] = target_dir

            job_id = f"{compute_next_id(self.bus_dir)}-{datetime.now().strftime('%H%M%S%f')[:9]}"
            valid_atts: list[str] = []
            for raw in attachments or []:
                p = Path(raw).resolve()
                if p.is_file() and str(p) not in valid_atts:
                    valid_atts.append(str(p))

            job = {
                "job_id": job_id,
                "created_at": _now_iso(),
                "source": source,
                "job_kind": job_kind,
                "executor": executor or self.cfg.get("default_executor", "agy"),
                "target_dir": target_dir or self.state.get("last_target_dir", ""),
                "prompt": prompt,
                "attachments": valid_atts[:MAX_ATTACHMENTS_PER_JOB],
                "new_chat": bool(new_chat),
                "new_chat_url": new_chat_url or (self.cfg.get("gem_url") or ""),
                "retry_count": 0,
            }
            dest = self._pending_dir() / f"{job_id}.json"
            dest.write_text(json.dumps(job, ensure_ascii=False, indent=2), encoding="utf-8")
            self._save_state()

        self.log_event(
            "INFO",
            f"Enqueued web job {job_id} ({source}, kind={job_kind}, new_chat={new_chat}, {len(job['attachments'])} attachments)",
        )
        return job

    def claim_next_web_job(self) -> dict[str, Any] | None:
        with self.lock:
            self.reload_config()
            if self.state.get("paused") or self.state["status"] in {"PAUSED_HUMAN", "STOPPED", "EXECUTING", "READY_FOR_IDE"}:
                return None
            if self.state.get("active_job"):
                started = self.state["active_job"].get("dispatched_ts", 0)
                if started and (time.time() - started) > 900:
                    old_jid = self.state["active_job"].get("job_id", "")
                    self.log_event("WARN", f"Active web job {old_jid} timed out; requeuing if eligible")
                    self._requeue_or_fail_inflight(
                        self._inflight_dir() / f"{old_jid}.json",
                        int(self.cfg.get("max_job_retries", 2)),
                        reason="timeout_900s",
                    )
                    self.state["active_job"] = None
                    self.state["status"] = "IDLE"
                    self._save_state()
                else:
                    return None

            cooldown = float(self.cfg.get("cooldown_seconds", 6))
            if self.last_web_send_ts and (time.time() - self.last_web_send_ts) < cooldown:
                return None

            pending = self.list_pending_jobs()
            if not pending:
                return None

            # Prioritize new_chat rollover jobs over normal queued jobs so overflow recovery runs first
            job_file = pending[0]
            job: dict[str, Any] | None = None
            for cand_file in pending:
                try:
                    cand_job = json.loads(cand_file.read_text(encoding="utf-8"))
                except Exception as exc:
                    self.log_event("ERROR", f"Invalid pending job {cand_file.name}: {exc}")
                    shutil.move(str(cand_file), str(self._failed_dir() / cand_file.name))
                    continue
                if job is None:
                    job_file = cand_file
                    job = cand_job
                if cand_job.get("new_chat"):
                    job_file = cand_file
                    job = cand_job
                    break
            if job is None:
                return None

            if job.get("new_chat"):
                self.state["session_turns"] = 0
                self.state["session_est_chars"] = 0
                self.state["last_sent_snapshot_hashes"] = {}

            out_prompt = job["prompt"]
            is_first_turn = int(self.state.get("session_turns", 0)) == 0
            if (
                self.cfg.get("auto_inject_protocol", True)
                and is_first_turn
                and job.get("job_kind") not in {"test", "rollover_ask"}
                and "[SYSTEM PROTOCOL" not in out_prompt
            ):
                out_prompt = COMPACT_PROTOCOL_HEADER + out_prompt

            encoded_attachments: list[dict[str, Any]] = []
            payload_chars = len(out_prompt)
            for path_str in job.get("attachments", [])[:MAX_ATTACHMENTS_PER_JOB]:
                p = Path(path_str)
                if not p.is_file():
                    self.log_event("WARN", f"Attachment missing, skipped: {path_str}")
                    continue
                size = p.stat().st_size
                if size > MAX_ATTACHMENT_BYTES:
                    self.log_event("WARN", f"Attachment too large ({size}B), skipped: {p.name}")
                    continue
                mime, _ = mimetypes.guess_type(p.name)
                if not mime:
                    mime = "text/markdown" if p.suffix.lower() == ".md" else "application/octet-stream"
                raw_bytes = p.read_bytes()
                encoded_attachments.append({
                    "name": p.name,
                    "mime": mime,
                    "size": size,
                    "content_b64": base64.b64encode(raw_bytes).decode("ascii"),
                })
                payload_chars += min(size, 600_000)
                if p.name.endswith("_snapshot.md"):
                    self.state.setdefault("last_sent_snapshot_hashes", {})[p.name] = pack_context.snapshot_content_sha256(p)

            job_id = job.get("job_id") or job_file.stem
            shutil.move(str(job_file), str(self._inflight_dir() / f"{job_id}.json"))
            self.last_web_send_ts = time.time()
            self.state["status"] = "WAITING_WEB"
            self.state["continuation_buffer"] = ""
            self.state["continuation_count"] = 0
            self.state["session_turns"] = int(self.state.get("session_turns", 0)) + 1
            self.state["session_est_chars"] = int(self.state.get("session_est_chars", 0)) + payload_chars
            self.state["active_job"] = {
                "job_id": job_id,
                "source": job.get("source", ""),
                "job_kind": job.get("job_kind", "normal"),
                "executor": job.get("executor", self.cfg.get("default_executor", "agy")),
                "target_dir": job.get("target_dir", ""),
                "new_chat": bool(job.get("new_chat", False)),
                "dispatched_at": _now_iso(),
                "dispatched_ts": time.time(),
            }
            self._save_state()

        self.log_event(
            "INFO",
            f"Dispatched job {job_id} to browser extension (turn={self.state['session_turns']}, new_chat={job.get('new_chat')}, {len(encoded_attachments)} attachments)",
        )
        return {
            "job_id": job_id,
            "prompt": out_prompt,
            "attachments": encoded_attachments,
            "new_chat": bool(job.get("new_chat", False)),
            "new_chat_url": job.get("new_chat_url") or self.cfg.get("gem_url") or "https://gemini.google.com/app",
            "expect_bridge_end": True,
        }

    # ── Session Rollover (Proactive & Reactive) ─────────────────────────────

    def _should_proactive_rollover(self) -> bool:
        if not self.cfg.get("auto_rollover_enabled", True):
            return False
        max_turns = int(self.cfg.get("max_session_turns", 12))
        max_chars = int(self.cfg.get("max_session_chars", 1_200_000))
        return (
            int(self.state.get("session_turns", 0)) >= max_turns
            or int(self.state.get("session_est_chars", 0)) >= max_chars
        )

    def trigger_rollover(self, next_prompt: str = "", next_attachments: list[str] | None = None, reason: str = "manual") -> dict[str, Any]:
        """Ask current web session for a compact [[[BRIDGE_HANDOFF]]] summary, then automatically switch to a fresh chat."""
        with self.lock:
            self.state["deferred_after_rollover"] = {
                "prompt": next_prompt,
                "attachments": next_attachments or [],
                "reason": reason,
                "target_dir": self.state.get("last_target_dir", ""),
            }
            self._save_state()

        ask_prompt = (
            "[BRIDGE AUTO · ROLLOVER] 当前网页会话上下文即将达到换窗阈值，系统将在收到你的交接摘要后自动开启新对话续跑。\n"
            "请不要下发代码任务，只需在 1500 字以内将当前任务总目标、已完成改动、当前进展、未完成步骤与关键禁令压缩为一份精炼交接摘要，严格按以下格式输出：\n\n"
            "[[[BRIDGE_HANDOFF]]]\n"
            "# 会话换窗交接摘要\n"
            "- 目标目录: ...\n"
            "- 总目标: ...\n"
            "- 已完成: ...\n"
            "- 待继续: ...\n"
            "- 关键约束/坑点: ...\n"
            "[[[/BRIDGE_HANDOFF]]]\n"
            "[[[BRIDGE_END]]]"
        )
        job = self.enqueue_web_job(
            prompt=ask_prompt,
            attachments=[],
            source=f"rollover:{reason}",
            job_kind="rollover_ask",
            reset_round=False,
        )
        self.log_event("INFO", f"Initiated proactive session rollover ({reason}); waiting for BRIDGE_HANDOFF")
        return {"ok": True, "action": "rollover_requested", "job": job}

    def _start_fresh_chat_with_handoff(self, handoff_text: str, reason: str) -> dict[str, Any]:
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        handoff_file = self.bus_dir / "02-outbox_from_agy" / f"session_handoff_{stamp}.md"
        handoff_file.write_text(handoff_text.strip() + "\n", encoding="utf-8")

        with self.lock:
            deferred = self.state.get("deferred_after_rollover") or {}
            self.state["deferred_after_rollover"] = None
            target_dir = deferred.get("target_dir") or self.state.get("last_target_dir", "")
            self._save_state()

        attachments: list[str] = [str(handoff_file)]
        # Attach latest snapshot (or repack target_dir freshly)
        if target_dir and Path(target_dir).is_dir():
            snap_file = self.bus_dir / "03-context_snapshots" / f"{Path(target_dir).name}_snapshot.md"
            try:
                pack_context.pack(Path(target_dir), snap_file, [], 120, 1500, 200)
                attachments.append(str(snap_file))
            except Exception as exc:
                self.log_event("WARN", f"Rollover repack failed: {exc}")
        for extra in deferred.get("attachments", []):
            if Path(extra).is_file() and extra not in attachments:
                attachments.append(extra)

        follow_prompt = deferred.get("prompt", "").strip()
        prompt = (
            f"[BRIDGE AUTO · NEW SESSION] 已完成自动换窗接力（原因：{reason}）。\n"
            f"已附加前序会话交接摘要 `{handoff_file.name}` 及最新上下文快照。\n"
            + (f"本轮衔接指令：\n{follow_prompt}\n" if follow_prompt else "请阅读交接摘要与最新快照，无缝继续推进未完成步骤。\n")
            + "请按 agy-bridge v2 协议输出 `[[[BRIDGE_TASK]]]` / `[[[BRIDGE_FETCH]]]` / `[[[BRIDGE_DONE]]]`（末尾务必附 `[[[BRIDGE_END]]]`）。"
        )
        job = self.enqueue_web_job(
            prompt=prompt,
            attachments=attachments,
            source=f"rollover_new_chat:{reason}",
            target_dir=target_dir,
            job_kind="normal",
            new_chat=True,
            new_chat_url=self.cfg.get("gem_url") or "",
        )
        if self.cfg.get("windows_toast", False):
            send_windows_toast("Gemini Bridge 自动换窗接力", "上下文已压缩交接并开启新对话无缝续跑。", enabled=True)
        return {"ok": True, "action": "rollover_dispatched", "job": job}

    def _handle_reactive_context_overflow(self, detail: str) -> dict[str, Any]:
        """When web page reports context overflow, compile recent receipts locally and start a fresh chat automatically."""
        outbox = self.bus_dir / "02-outbox_from_agy"
        recent_receipts = sorted(outbox.glob("*-receipt.md"), key=lambda p: p.stat().st_mtime, reverse=True)[:3]
        parts = [
            "# 应急换窗交接包（网页端触发上下文超限自动恢复）",
            f"- 触发时间: {_now_iso()}",
            f"- 浏览器提示: {detail}",
            f"- 目标目录: `{self.state.get('last_target_dir', '')}`",
            "",
        ]
        for r in reversed(recent_receipts):
            parts.append(f"## 历史回执: {r.name}")
            parts.append(r.read_text(encoding="utf-8", errors="replace")[:4000])
            parts.append("")
        return self._start_fresh_chat_with_handoff("\n".join(parts), reason="reactive_context_overflow")

    # ── Extension status & reply handling ───────────────────────────────────

    def update_extension_status(self, data: dict[str, Any]) -> dict[str, Any]:
        event = (data.get("event") or "heartbeat").lower()
        need_reactive_overflow = False
        overflow_detail = ""
        pause_notify_reason = ""
        with self.lock:
            tab_changed = False
            if data.get("tab"):
                tab = data["tab"]
                tab_url = tab.get("url", "")
                prev_tab = self.state.get("bound_tab") or {}
                new_tab = {
                    "tabId": tab.get("tabId"),
                    "url": tab_url,
                    "title": tab.get("title", ""),
                    "browser": data.get("browser", "chromium"),
                    "lastSeen": _now_iso(),
                }
                tab_changed = any(
                    prev_tab.get(k) != new_tab.get(k)
                    for k in ("tabId", "url", "title", "browser")
                )
                self.state["bound_tab"] = new_tab
                # Auto-remember Gem home URL for automatic session rollover
                m = re.match(r"^(https://gemini\.google\.com/gem/[a-zA-Z0-9_-]+)", tab_url)
                if m and not self.cfg.get("gem_url"):
                    self.cfg["gem_url"] = m.group(1)
                    save_config(self.cfg, self.bus_dir)

            if event == "context_overflow":
                active = self.state.get("active_job")
                old_prompt = ""
                old_atts: list[str] = []
                old_target = ""
                if active and active.get("job_id"):
                    old_jid = str(active["job_id"])
                    inf_file = self._inflight_dir() / f"{old_jid}.json"
                    if inf_file.is_file():
                        try:
                            old_job = json.loads(inf_file.read_text(encoding="utf-8"))
                            old_prompt = str(old_job.get("prompt") or "")
                            # Strip injected protocol header so fresh chat won't duplicate it
                            old_prompt = re.sub(
                                r"^\s*\[SYSTEM PROTOCOL[\s\S]*?\[END PROTOCOL\]\s*",
                                "",
                                old_prompt,
                            ).strip()
                            old_atts = [str(a) for a in (old_job.get("attachments") or []) if a]
                            old_target = str(old_job.get("target_dir") or "")
                        except Exception:
                            pass
                        shutil.move(str(inf_file), str(self._sent_dir() / f"rolled_over_{inf_file.name}"))

                existing_def = self.state.get("deferred_after_rollover") or {}
                merged_prompts = [p for p in (existing_def.get("prompt", "").strip(), old_prompt) if p]
                merged_atts: list[str] = []
                for a in (*(existing_def.get("attachments") or []), *old_atts):
                    if a not in merged_atts:
                        merged_atts.append(a)
                self.state["deferred_after_rollover"] = {
                    "prompt": "\n\n".join(merged_prompts),
                    "attachments": merged_atts,
                    "reason": "reactive_context_overflow",
                    "target_dir": old_target or existing_def.get("target_dir") or self.state.get("last_target_dir", ""),
                }
                self.state["active_job"] = None
                self.state["status"] = "IDLE"
                self._save_state()
                need_reactive_overflow = True
                overflow_detail = str(data.get("detail") or "context_overflow")
            elif event in {"captcha_blocked", "login_required", "rate_limited", "dom_error", "attachment_failed"}:
                reason = data.get("detail") or f"浏览器上报异常: {event}"
                active = self.state.get("active_job")
                if active and event in {"dom_error", "attachment_failed"}:
                    self._requeue_or_fail_inflight(
                        self._inflight_dir() / f"{active['job_id']}.json",
                        int(self.cfg.get("max_job_retries", 2)),
                        reason=event,
                    )
                self.state["status"] = "PAUSED_HUMAN"
                self.state["paused"] = True
                self.state["pause_reason"] = reason
                self.state["active_job"] = None
                self._save_state()
                pause_notify_reason = reason
            else:
                # Heartbeat throttling: persist only when tab metadata changed or save interval elapsed
                if tab_changed or (time.monotonic() - self._last_state_save_ts) >= HEARTBEAT_SAVE_INTERVAL_SEC:
                    self._save_state()

        if need_reactive_overflow:
            self.log_event("WARN", "Context overflow detected on web; auto-rolling over to fresh chat")
            self._handle_reactive_context_overflow(overflow_detail)
            return self.get_public_status()

        if pause_notify_reason:
            self.log_event("WARN", f"Paused by browser event ({event}): {pause_notify_reason}")
            self._record_completion(
                kind="paused_human",
                title="Gemini Bridge 已暂停（需人工介入）",
                summary=pause_notify_reason,
                level="warn",
            )
        return self.get_public_status()

    def handle_web_reply(self, data: dict[str, Any]) -> dict[str, Any]:
        job_id = str(data.get("job_id") or "")
        chunk = str(data.get("reply_markdown") or "")
        is_cont = bool(data.get("is_continuation", False))
        manual_grab = bool(data.get("manual_grab", False))

        with self.lock:
            completed: list[str] = self.state.setdefault("completed_job_ids", [])
            if job_id and not is_cont and not manual_grab and job_id in completed:
                self.log_event("WARN", f"Duplicate reply ignored for already-completed job {job_id}")
                return {"ok": True, "action": "duplicate_ignored"}

            active = self.state.get("active_job") or {}
            if is_cont and self.state.get("continuation_buffer"):
                combined = self.state["continuation_buffer"].rstrip() + "\n" + chunk.lstrip()
            else:
                combined = chunk
            self.state["continuation_buffer"] = combined
            self.state["session_est_chars"] = int(self.state.get("session_est_chars", 0)) + len(chunk)
            self._save_state()

        parsed = parse_web_reply(combined)
        kind = parsed["kind"]

        if kind == "TRUNCATED":
            with self.lock:
                max_cont = int(self.cfg.get("max_continuations", 3))
                if not manual_grab and self.state["continuation_count"] < max_cont:
                    self.state["continuation_count"] += 1
                    cnt = self.state["continuation_count"]
                    self._save_state()
                    self.log_event("INFO", f"Reply {job_id} appears truncated (open={parsed.get('open_block')}); continuation {cnt}/{max_cont}")
                    return {
                        "ok": True,
                        "action": "continue",
                        "continuation_index": cnt,
                        "prompt": (
                            "你的上一条协议回复被截断（缺少闭合标记或 `[[[BRIDGE_END]]]`）。"
                            "请严格从中断处无缝继续输出剩余内容，不要重复前面已输出的内容，最后务必独占一行输出 `[[[BRIDGE_END]]]`。"
                        ),
                    }
                fail_jid = job_id or str(active.get("job_id") or "")
                if fail_jid:
                    inf_file = self._inflight_dir() / f"{fail_jid}.json"
                    if inf_file.is_file():
                        shutil.move(str(inf_file), str(self._failed_dir() / f"truncated_{inf_file.name}"))
                self.state["status"] = "PAUSED_HUMAN"
                self.state["paused"] = True
                self.state["pause_reason"] = "网页端回复在续传后仍未闭合协议块，请检查网页端。"
                self.state["active_job"] = None
                self._save_state()
            self._record_completion(
                kind="paused_human",
                title="Gemini Bridge 已暂停",
                summary="网页端回复多次续传仍被截断，请检查页面。",
                level="warn",
            )
            return {"ok": False, "action": "pause", "reason": "truncation_limit_exceeded"}

        with self.lock:
            job_target = active.get("target_dir") or self.state.get("last_target_dir", "")
            job_executor = active.get("executor") or self.cfg.get("default_executor", "agy")
            job_kind = active.get("job_kind", "normal")
            if job_id and not manual_grab:
                self._finalize_inflight_job(job_id)
                completed = self.state.setdefault("completed_job_ids", [])
                completed.append(job_id)
                if len(completed) > 100:
                    del completed[:-100]
            elif manual_grab:
                if active.get("job_id"):
                    act_jid = str(active["job_id"])
                    self._finalize_inflight_job(act_jid)
                    completed = self.state.setdefault("completed_job_ids", [])
                    if act_jid not in completed:
                        completed.append(act_jid)
                        if len(completed) > 100:
                            del completed[:-100]
                # If paused due to send-click dom_error and user manually sent & grabbed reply, clear stale requeued dom_error job(s)
                if self.state.get("paused") and "多次点击发送失败" in str(self.state.get("pause_reason") or ""):
                    for pfile in sorted(self._pending_dir().glob("*.json")):
                        try:
                            pdata = json.loads(pfile.read_text(encoding="utf-8"))
                            if pdata.get("last_retry_reason") == "dom_error":
                                dest = self._sent_dir() / pfile.name
                                shutil.move(str(pfile), str(dest))
                                self.log_event("INFO", f"Cleared stale dom_error pending job {pfile.stem} after manual grab")
                        except Exception:
                            pass
            self.state["active_job"] = None
            self.state["continuation_buffer"] = ""
            self.state["continuation_count"] = 0
            self._save_state()

        raw_log = self.bus_dir / "logs" / f"web_reply_{datetime.now().strftime('%Y%m%d-%H%M%S')}.md"
        raw_log.write_text(combined, encoding="utf-8")

        if kind == "HANDOFF":
            with self.lock:
                self.state["status"] = "IDLE"
                self.state["paused"] = False
                self.state["pause_reason"] = ""
                self._save_state()
            return self._start_fresh_chat_with_handoff(parsed["summary"], reason="proactive_handoff")

        if kind == "DONE":
            summary = parsed.get("summary", "").strip()
            with self.lock:
                self.state["status"] = "IDLE"
                self.state["paused"] = False
                self.state["pause_reason"] = ""
                self._save_state()
            self.log_event("INFO", f"Web Gemini signaled DONE: {summary[:160]}")
            self._record_completion(
                kind="done",
                title="Gemini Bridge 任务链完成",
                summary=summary or "云端已标记本阶段完成。",
                level="info",
            )
            return {"ok": True, "action": "done", "summary": summary}

        if kind == "FETCH":
            with self.lock:
                self.state["status"] = "IDLE"
                self.state["paused"] = False
                self.state["pause_reason"] = ""
                self._save_state()
            return self._handle_fetch_request(parsed, fallback_target=job_target, fallback_executor=job_executor)

        if kind == "TASK":
            res = bridge_inbox.materialize_web_reply(self.bus_dir, combined)
            task_id = res["task_id"]
            self.log_event(
                "INFO",
                f"Materialized web task {task_id} -> {Path(res['task_file']).name} ({len(res['attachments'])} files)",
            )
            with self.lock:
                self.state["last_task_id"] = task_id
                if res["meta"].get("target_dir"):
                    self.state["last_target_dir"] = res["meta"]["target_dir"]
                self.state["status"] = "IDLE"
                self.state["paused"] = False
                self.state["pause_reason"] = ""
                self._save_state()
            self.inbox_wake.set()
            return {"ok": True, "action": "ingested", "task_id": task_id}

        with self.lock:
            if job_kind == "test":
                self.state["status"] = "IDLE"
                self._save_state()
                self.log_event("INFO", f"Connectivity test succeeded; reply len={len(combined)}")
                return {"ok": True, "action": "test_ok"}
            self.state["status"] = "PAUSED_HUMAN"
            self.state["paused"] = True
            self.state["pause_reason"] = "网页端返回普通文本（无协议块），可能需要你回答问题或确认方案。"
            self._save_state()
        self.log_event("WARN", f"Plain web reply saved to {raw_log.name}; pausing for user review")
        self._record_completion(
            kind="paused_plain",
            title="Gemini 网页端回复需人工查看",
            summary=combined[:220] or "网页端未输出任务单协议块。",
            level="warn",
        )
        return {"ok": True, "action": "paused_plain", "log": str(raw_log)}

    # ── 0-Token On-Demand FETCH handler ─────────────────────────────────────

    def _is_path_allowed_for_fetch(self, p: Path, extra_root: str = "") -> bool:
        resolved = p.resolve()
        roots = [Path(r).resolve() for r in self.cfg.get("fetch_allowed_roots", []) if r]
        if extra_root:
            try:
                extra_p = Path(extra_root).resolve()
                if extra_p.exists():
                    roots.append(extra_p)
            except Exception:
                pass
        return any(resolved == root or resolved.is_relative_to(root) for root in roots)

    def _handle_fetch_request(
        self,
        parsed: dict[str, Any],
        fallback_target: str,
        fallback_executor: str,
    ) -> dict[str, Any]:
        fetch_limit_reason = ""
        with self.lock:
            max_fetch = int(self.cfg.get("max_fetch_per_round", 4))
            if self.state["fetch_count_this_round"] >= max_fetch:
                fetch_limit_reason = f"本轮 FETCH 反查已达上限 ({max_fetch})，已暂停防止循环。"
                self.state["status"] = "PAUSED_HUMAN"
                self.state["paused"] = True
                self.state["pause_reason"] = fetch_limit_reason
                self._save_state()
            else:
                self.state["fetch_count_this_round"] += 1
                self._save_state()

        if fetch_limit_reason:
            self.log_event("WARN", fetch_limit_reason)
            self._record_completion(
                kind="paused_human",
                title="Gemini Bridge 已暂停",
                summary=fetch_limit_reason,
                level="warn",
            )
            return {"ok": False, "action": "pause", "reason": "fetch_limit"}

        # NEVER add untrusted web parsed['target_dir'] into allowed roots whitelist!
        # Only use it to resolve relative path hints, then enforce whitelist against cfg + trusted fallback_target.
        trusted_root = fallback_target or self.state.get("last_target_dir", "")
        resolve_base_str = parsed.get("target_dir") or trusted_root
        base_dir = Path(resolve_base_str).resolve() if resolve_base_str else None
        req_paths = parsed.get("paths") or []
        mode = parsed.get("mode", "attach")
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        fetch_out_dir = self.bus_dir / "03-context_snapshots" / f"fetch_{stamp}"
        fetch_out_dir.mkdir(parents=True, exist_ok=True)

        ready_files: list[str] = []
        notes: list[str] = []
        used_out_names: set[str] = set()

        def _alloc_out_name(cand: Path, suffix_override: str = "") -> str:
            base_name = cand.name
            if base_dir and cand.is_relative_to(base_dir):
                rel_parts = cand.relative_to(base_dir).parts
                if len(rel_parts) > 1:
                    base_name = "__".join(rel_parts)
            if suffix_override:
                base_name = f"{base_name}{suffix_override}"
            candidate_name = base_name
            if candidate_name in used_out_names or (fetch_out_dir / candidate_name).exists():
                p_stem = Path(base_name).stem
                p_suf = Path(base_name).suffix
                seq = 2
                while f"{p_stem}_{seq}{p_suf}" in used_out_names or (fetch_out_dir / f"{p_stem}_{seq}{p_suf}").exists():
                    seq += 1
                candidate_name = f"{p_stem}_{seq}{p_suf}"
            used_out_names.add(candidate_name)
            return candidate_name

        for raw in req_paths:
            cand = Path(raw)
            if not cand.is_absolute() and base_dir:
                cand = (base_dir / cand).resolve()
            else:
                cand = cand.resolve()

            if not self._is_path_allowed_for_fetch(cand, trusted_root):
                notes.append(f"- `{raw}`: [BLOCKED] 不在 fetch_allowed_roots 白名单内")
                continue
            if not cand.exists():
                notes.append(f"- `{raw}`: [NOT FOUND]")
                continue
            if cand.is_dir() or mode == "pack":
                snap_name = _alloc_out_name(cand, suffix_override="_fetch_snapshot.md")
                snap_file = fetch_out_dir / snap_name
                pack_context.pack(cand, snap_file, [], 120, 1200, 120)
                ready_files.append(str(snap_file))
                notes.append(f"- `{raw}` -> 已打包脱敏快照 `{snap_file.name}`")
                continue
            if pack_context.is_sensitive_file(cand):
                notes.append(f"- `{raw}`: [BLOCKED] 命中敏感文件规则")
                continue

            ext = cand.suffix.lower()
            if ext in pack_context.BINARY_EXTS or ext in {".pdf", ".docx", ".xlsx"} or pack_context.is_binary_text_check(cand):
                ready_files.append(str(cand))
                notes.append(f"- `{raw}` -> 已原样附加二进制/文档文件 `{cand.name}` ({cand.stat().st_size}B)")
            else:
                safe_text = pack_context.redact_secrets(cand.read_text(encoding="utf-8", errors="replace"))
                out_name = _alloc_out_name(cand)
                safe_copy = fetch_out_dir / out_name
                safe_copy.write_text(safe_text, encoding="utf-8")
                ready_files.append(str(safe_copy))
                notes.append(f"- `{raw}` -> 已脱敏附加 `{safe_copy.name}` ({len(safe_text)} chars)")

        prompt_lines = [
            f"[BRIDGE AUTO · FETCH RESULT] 已按你的 `[[[BRIDGE_FETCH]]]` 请求零 Token 抓取本机文件（{len(ready_files)} 个附件）：",
            *notes,
            "",
            "请直接阅读附件继续规划，并输出标准 `[[[BRIDGE_TASK]]]` / `[[[BRIDGE_DONE]]]` 协议块（末尾独占一行附 `[[[BRIDGE_END]]]`）。",
        ]
        self.enqueue_web_job(
            prompt="\n".join(prompt_lines),
            attachments=ready_files,
            source="auto_fetch",
            executor=fallback_executor,
            target_dir=trusted_root,
            job_kind="fetch_reply",
        )
        self.log_event("INFO", f"Fulfilled FETCH request with {len(ready_files)} attachments (0 local tokens)")
        return {"ok": True, "action": "fetch_enqueued", "attachments": len(ready_files)}

    # ── Local Inbox Watcher & Executor ──────────────────────────────────────

    def inbox_worker_loop(self) -> None:
        self.log_event("INFO", "Local inbox dispatcher thread started")
        while not self.stop_event.is_set():
            self.inbox_wake.wait(timeout=2.5)
            self.inbox_wake.clear()
            if self.stop_event.is_set():
                break
            try:
                self._process_inbox_once()
            except Exception as exc:
                self.log_event("ERROR", f"Inbox loop error: {exc}\n{traceback.format_exc()}")

    def _scan_inbox_tasks(self) -> list[dict[str, Any]]:
        tasks, _ = bridge_inbox.scan_inbox_tasks(
            self.bus_dir,
            default_executor=self.cfg.get("default_executor", "agy"),
            auto_continue_default=bool(self.cfg.get("auto_continue_default", True)),
            include_content=True,
        )
        for t in tasks:
            t["path"] = Path(t["path"])
        return tasks

    def _process_inbox_once(self) -> None:
        with self.lock:
            self.reload_config()
            if self.state.get("paused") or self.state["status"] in {"PAUSED_HUMAN", "STOPPED", "EXECUTING", "READY_FOR_IDE"}:
                return

        tasks = self._scan_inbox_tasks()
        if not tasks:
            return

        task = tasks[0]
        task_id = task["task_id"]
        if task_id in self.rejected_tasks:
            return
        if not task["ready"]:
            self.log_event("WARN", f"Task {task_id} attachments not ready; waiting")
            return

        with self.lock:
            max_rounds = int(self.cfg.get("max_rounds", 5))
            if self.state["current_round"] >= max_rounds and task_id not in self.approved_tasks:
                self.state["status"] = "PAUSED_HUMAN"
                self.state["paused"] = True
                self.state["pause_reason"] = f"已达自动闭环上限 {max_rounds} 轮，执行 {task_id} 前请人工确认继续。"
                self.state["pending_approval"] = {
                    "task_id": task_id,
                    "task_file": str(task["path"]),
                    "executor": task["executor"],
                    "target_dir": task["target_dir"],
                    "findings": [{"rule": "max_rounds_reached", "source": "daemon", "snippet": f"round={self.state['current_round']}/{max_rounds}"}],
                    "created_at": _now_iso(),
                }
                self._save_state()
                self.log_event("WARN", f"Round limit reached before task {task_id}")
                self._record_completion(
                    kind="paused_human",
                    title="Gemini Bridge 达轮次上限",
                    summary=f"任务 {task_id} 暂停，请点击放行或运行 bridge_ctl approve",
                    task_id=task_id,
                    level="warn",
                )
                return

        if task_id not in self.approved_tasks:
            att_contents: list[tuple[str, str]] = []
            for att in task["attachments"]:
                ap = self.bus_dir / "01-inbox_from_gemini" / att["file"]
                if ap.is_file():
                    att_contents.append((att["file"], ap.read_text(encoding="utf-8", errors="replace")))
            findings = audit_task_safety(task["text"], att_contents)
            if findings:
                with self.lock:
                    self.state["status"] = "PAUSED_HUMAN"
                    self.state["paused"] = True
                    rules = ", ".join(sorted({f["rule"] for f in findings}))
                    self.state["pause_reason"] = f"任务 {task_id} 命中高危规则 ({rules})，已拦截等待拍板。"
                    self.state["pending_approval"] = {
                        "task_id": task_id,
                        "task_file": str(task["path"]),
                        "executor": task["executor"],
                        "target_dir": task["target_dir"],
                        "findings": findings,
                        "created_at": _now_iso(),
                    }
                    self._save_state()
                self.log_event("WARN", f"Safety gate blocked task {task_id}: {rules}")
                self._record_completion(
                    kind="paused_human",
                    title=f"高危拦截：{task_id}",
                    summary=f"命中规则: {rules}。请在扩展面板或运行 bridge_ctl approve/reject 处理。",
                    task_id=task_id,
                    level="warn",
                )
                return

        executor = task["executor"] if task["executor"] in {"agy", "dsh"} else self.cfg.get("default_executor", "agy")
        dispatch_mode = (self.cfg.get("agy_dispatch_mode") or "cli").strip().lower()
        if dispatch_mode == "ui":
            dispatch_mode = "ide"
        if executor == "agy" and dispatch_mode == "ide":
            self._stage_task_for_ide(task)
            return

        self._execute_task(task)

    def _build_executor_prompt(self, task: dict[str, Any], executor: str) -> str:
        bus_str = str(self.bus_dir)
        task_id = task["task_id"]
        task_file = str(task["path"])
        task_type = task.get("type", "PLAN")
        receipt_path = str(self.bus_dir / "02-outbox_from_agy" / f"{task_id}-receipt.md")
        has_attachments = bool(task.get("attachments"))
        exec_guidance = (
            "1. 本单为云端修改规划（PLAN 模式）：请直接读取目标目录中的真实文件，严格按照任务单列出的逐文件修改方案，使用原生文件编辑工具（edit_file / write_file）精准落地每一项改动，并严格遵守 `forbidden` 禁令。"
            if (task_type == "PLAN" or not has_attachments)
            else "1. 请按任务单步骤落地文件/补丁并运行全部校验命令，严格遵守 `forbidden` 禁令；如外挂脚本仅因微小上下文差异无法应用，按任务单明确设计用原生编辑工具精准落盘并在回执中如实说明。"
        )
        inbox_py = str(Path(__file__).resolve().parent / "bridge_inbox.py")
        return (
            f"请立即按照 `gemini-bridge` Skill（v2.2 本机总线目录 `{bus_str}`）执行收件箱任务单 `{task_file}`（task_id=`{task_id}`）。\n"
            f"要求：\n"
            f"{exec_guidance}\n"
            f"2. 修改重要已有文件前先调用 `py -3 \"{inbox_py}\" --bridge \"{bus_str}\" backup \"{task_id}\" --base \"<target_dir>\" ...`。\n"
            f"3. 运行任务单规定的全部验收测试与语法检查，若测试报错先根据真实堆栈修完再复测，保留真实退出码与关键输出。\n"
            f"4. 完成后必须将精炼客观回执写入 `{receipt_path}`，包含：执行端（`{executor.upper()}`）、状态（`COMPLETED` / `PARTIAL` / `FAILED` / `BLOCKED`）、变更文件清单与增删行数、测试退出码与关键输出。\n"
            f"5. 若目标目录发生代码/文件改动，调用 `pack_context.py --bus \"{bus_str}\" --target \"<target_dir>\"` 刷新快照（不要加 `--auto-send`，守护进程会自动回传）。\n"
            f"6. 归档任务单：`py -3 \"{inbox_py}\" --bridge \"{bus_str}\" archive \"{task_id}\"`。"
        )

    def build_executor_cmd(
        self,
        executor: str,
        prompt: str,
        resume_session_id: str = "",
    ) -> tuple[list[str], str | None]:
        """Build CLI invocation for AGY or DSH (supports resuming existing local conversation for prompt cache hits)."""
        if executor == "dsh":
            cmd = [
                *_resolve_executable(self.cfg.get("dsh_bin", "dsh")),
                "--profile",
                "headless",
                "--permission-mode",
                self.cfg.get("dsh_permission_mode", "workspace-write"),
                "--approval-policy",
                self.cfg.get("dsh_approval_policy", "never"),
                "--add-dir",
                str(self.bus_dir),
            ]
            if resume_session_id:
                cmd.extend(["--session-id", resume_session_id])
            cmd.extend(self.cfg.get("dsh_extra_args", []))
            cmd.append("-")
            return cmd, prompt
        cmd = [
            *_resolve_executable(self.cfg.get("agy_bin", "agy")),
            "--mode",
            self.cfg.get("agy_mode", "auto"),
            "--output-format",
            "json",
            "--add-dir",
            str(self.bus_dir),
        ]
        if resume_session_id:
            cmd.extend(["--conversation", resume_session_id])
        if self.cfg.get("agy_skip_permissions", False):
            cmd.append("--dangerously-skip-permissions")
        cmd.extend(self.cfg.get("agy_extra_args", []))
        cmd.extend(["-p", prompt])
        return cmd, None

    @staticmethod
    def parse_agy_json_output(stdout_text: str) -> dict[str, Any]:
        """Extract conversation_id, response, and cache_read_tokens from `agy --output-format json` stdout.
        Tolerates leading warning text and pretty-printed multi-line JSON."""
        raw = (stdout_text or "").strip()
        if not raw:
            return {}
        decoder = json.JSONDecoder()
        last_valid: dict[str, Any] = {}
        idx = 0
        n = len(raw)
        while idx < n:
            brace = raw.find("{", idx)
            if brace == -1:
                break
            try:
                obj, end = decoder.raw_decode(raw, brace)
                if isinstance(obj, dict) and (
                    "conversation_id" in obj or "response" in obj or "denied_actions" in obj
                ):
                    last_valid = obj
                idx = max(end, brace + 1)
            except json.JSONDecodeError:
                idx = brace + 1
        return last_valid

    @staticmethod
    def parse_dsh_session_id(stdout_text: str, stderr_text: str = "") -> str:
        """Best-effort extract session_id from DSH stdout/stderr if emitted."""
        combined = f"{stdout_text or ''}\n{stderr_text or ''}"
        for pat in (
            r'"session_id"\s*:\s*"([a-zA-Z0-9._-]{4,})"',
            r"(?i)\bsession[_ -]?id\s*[:=]\s*`?([a-zA-Z0-9._-]{4,})`?",
        ):
            matches = re.findall(pat, combined)
            if matches:
                return str(matches[-1]).strip()
        return ""

    @staticmethod
    def _terminate_process_tree(proc: subprocess.Popen[Any] | None) -> None:
        if proc is None or proc.poll() is not None:
            return
        if os.name == "nt":
            try:
                subprocess.run(
                    ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                    capture_output=True,
                    timeout=5,
                )
            except Exception:
                pass
        try:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    proc.kill()
        except Exception:
            pass

    @staticmethod
    def _project_key(target_dir: str) -> str:
        raw = (target_dir or "").strip()
        if not raw:
            return "_default"
        try:
            return str(Path(raw).resolve()).replace("\\", "/").lower()
        except Exception:
            return raw.replace("\\", "/").lower()

    def get_reusable_local_session(self, target_dir: str, executor: str) -> str:
        """Return existing local AGY/DSH conversation ID for target_dir if under turn budget."""
        if not self.cfg.get("reuse_local_session", True):
            return ""
        max_turns = int(self.cfg.get("max_local_session_turns", 8))
        key = self._project_key(target_dir)
        with self.lock:
            entry = (self.state.get("project_sessions") or {}).get(key) or {}
            field = "agy_conv_id" if executor == "agy" else "dsh_session_id"
            turns_field = "agy_turns" if executor == "agy" else "dsh_turns"
            sid = str(entry.get(field) or "")
            turns = int(entry.get(turns_field) or 0)
            if sid and turns < max_turns:
                return sid
        return ""

    def record_local_session(self, target_dir: str, executor: str, session_id: str, increment: bool = True) -> None:
        if not session_id:
            return
        key = self._project_key(target_dir)
        field = "agy_conv_id" if executor == "agy" else "dsh_session_id"
        turns_field = "agy_turns" if executor == "agy" else "dsh_turns"
        with self.lock:
            sessions = self.state.setdefault("project_sessions", {})
            entry = sessions.setdefault(key, {})
            if entry.get(field) != session_id:
                entry[field] = session_id
                entry[turns_field] = 1 if increment else 0
            elif increment:
                entry[turns_field] = int(entry.get(turns_field) or 0) + 1
            entry["updated_at"] = _now_iso()
            self._save_state()

    def clear_local_session(self, target_dir: str = "", executor: str = "") -> None:
        with self.lock:
            if not target_dir:
                self.state["project_sessions"] = {}
            else:
                key = self._project_key(target_dir)
                sessions = self.state.setdefault("project_sessions", {})
                if not executor:
                    sessions.pop(key, None)
                elif key in sessions:
                    field = "agy_conv_id" if executor == "agy" else "dsh_session_id"
                    turns_field = "agy_turns" if executor == "agy" else "dsh_turns"
                    sessions[key].pop(field, None)
                    sessions[key][turns_field] = 0
            self._save_state()

    def _agy_conv_api(self, method_name: str, payload: dict[str, Any], timeout: int = 15) -> dict[str, Any]:
        """Call local Antigravity Language Server ConversationService over Connect HTTP+JSON."""
        import urllib.request

        addr = self.agy_ls_address
        csrf = self.agy_csrf_token
        if not addr or not csrf:
            raise RuntimeError("ANTIGRAVITY_LS_ADDRESS / ANTIGRAVITY_CSRF_TOKEN 未就绪")
        url = f"http://{addr}/product.v1.ConversationService/{method_name}"
        req = urllib.request.Request(
            url,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Connect-Protocol-Version": "1",
                "x-antigravity-csrf-token": csrf,
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", errors="replace"))

    def _stage_task_for_ide(self, task: dict[str, Any]) -> None:
        """In-session IDE loop mode: hold audited task as READY_FOR_IDE for the active IDE conversation to claim."""
        task_id = task["task_id"]
        target_dir = task.get("target_dir") or ""
        slug = str((task.get("meta") or {}).get("slug") or "")
        with self.lock:
            if self.state["status"] == "STOPPED" or self.state.get("paused") or self.stop_event.is_set():
                return
            self.state["current_round"] += 1
            round_num = self.state["current_round"]
            self.state["fetch_count_this_round"] = 0
            self.state["last_task_id"] = task_id
            if target_dir:
                self.state["last_target_dir"] = target_dir
            self.state["pending_approval"] = None
            self.state["pause_reason"] = ""
            self.state["status"] = "READY_FOR_IDE"
            self.state["ide_pending_task"] = {
                "task_id": task_id,
                "task_file": str(task["path"]),
                "slug": slug,
                "type": task.get("type", "PLAN"),
                "executor": "agy",
                "target_dir": target_dir,
                "auto_continue": bool(task.get("auto_continue", True)),
                "round_num": round_num,
                "ready_at": _now_iso(),
                "ready_ts": time.time(),
            }
            self._save_state()
        self.log_event("INFO", f"Round {round_num}: task {task_id} passed audit -> READY_FOR_IDE (in-session IDE loop)")

    def launch_ide_worker_window(
        self,
        target_dir: str,
        completion_seq: int,
        reason: str = "dedicated_worker",
        is_handoff: bool = False,
        last_task_id: str = "",
        receipt_path: Path | None = None,
        force_new: bool = False,
        caller_conv_id: str = "",
    ) -> str:
        """Create (or reuse) a dedicated Antigravity IDE worker window (W1 for a chain, or W2 relay when W1 nears context limit)."""
        norm_target = str(Path(target_dir).resolve()).lower() if target_dir and Path(target_dir).exists() else (target_dir or "").strip().replace("\\", "/").rstrip("/").lower()
        with self.lock:
            if not is_handoff and not force_new:
                active_cid = str(self.state.get("ide_active_conv_id") or "").strip()
                active_target = str(self.state.get("ide_active_target_dir") or "").strip()
                last_hb = self.ide_worker_heartbeats.get(active_cid, 0.0)
                max_turns = int(self.cfg.get("max_ide_window_turns", 6))
                max_tok = int(self.cfg.get("ide_max_context_tokens", 180000))
                cur_turns = int(self.state.get("ide_window_turns", 0))
                cur_tok = int(self.state.get("ide_est_tokens", 0))
                same_proj = (not norm_target) or (not active_target) or (active_target == norm_target)
                if (
                    active_cid
                    and (time.time() - last_hb) <= 15.0
                    and same_proj
                    and cur_turns < max_turns
                    and cur_tok < max_tok
                ):
                    self.log_event(
                        "INFO",
                        f"Reused live IDE dedicated worker conversation {active_cid[:8]} (turns={cur_turns}/{max_turns}, tok={cur_tok}/{max_tok})",
                    )
                    return active_cid
            if is_handoff:
                handoff_seq = int(self.state.get("ide_handoff_seq", 0)) + 1
                self.state["ide_handoff_seq"] = handoff_seq
            else:
                handoff_seq = 0
                self.state["ide_handoff_seq"] = 0
            self._save_state()

        proj_label = Path(target_dir).name if target_dir else "workspace"
        ctl_py = str(Path(__file__).resolve().parent / "bridge_ctl.py")
        bus_str = str(self.bus_dir)

        if is_handoff:
            title = f"[Bridge] {proj_label} · 接力 #{handoff_seq}"
            intro = (
                f"你正在自动接棒上一个 Antigravity IDE 执行窗口的 `gemini-bridge` 闭环（接力 #{handoff_seq}，原因：{reason}）。\n"
                f"- 本机总线：`{bus_str}`\n"
                f"- 目标目录：`{target_dir or '(见下一轮任务单)'}`\n"
                f"- 上一轮已完成任务：`{last_task_id}`，回执位于 `{receipt_path}`\n"
            )
            ready_reply = f"接力窗口 #{handoff_seq} 已就绪，正在等待网页端下一轮任务单或收官信号"
            tags = ["gemini-bridge", "ide-handoff", proj_label]
        else:
            title = f"[Bridge] {proj_label} · 执行窗"
            intro = (
                f"你是项目 `{proj_label}` 的专属 `gemini-bridge` IDE 执行窗口（多轮任务链全程都在本窗口内完成，无需每轮开新窗；接近上下文上限时会自动换窗接力）。\n"
                f"- 本机总线：`{bus_str}`\n"
                f"- 目标目录：`{target_dir or '(见任务单)'}`\n"
            )
            ready_reply = f"专属执行窗口已就绪（{proj_label}），正在等待网页端下发规划任务单"
            tags = ["gemini-bridge", "ide-worker", proj_label]

        worker_prompt = (
            f"{intro}\n"
            f"请**立即**遵循 `gemini-bridge` Skill 的 `ide` 专属窗闭环协议：\n"
            f"1. **不要**重新打包发单（任务单已由主窗口或守护进程发往网页端）。\n"
            f"2. 直接挂载非阻塞后台等待命令（`run_command` 设 `WaitMsBeforeAsync=500`, `IsDaemon=False`, `NotificationTimeoutSeconds=1800`）：\n"
            f"   ```powershell\n"
            f"   py -3 \"{ctl_py}\" --bus \"{bus_str}\" wait-event --worker --since-seq {completion_seq} --timeout 1800\n"
            f"   ```\n"
            f"3. 挂起后简要回复「{ready_reply}」即可。\n"
            f"4. 后台命令退出唤醒本窗口后：\n"
            f"   - 若输出 JSON 中 `outcome == \"ready_for_ide\"`：立即执行 `ide-claim <task_id>` → 读取任务单并用原生 `edit_file`/`write_file` 落地修改与验收测试 → 写回执并归档 → 执行 `ide-submit <task_id>`；\n"
            f"   - 若 `ide-submit` 返回 `next_action == \"wait_next\"`，继续在本窗口挂下一个 `wait-event --worker --since-seq <completion_seq> --timeout 1800` 等待下一轮；\n"
            f"   - 若 `ide-submit` 返回 `next_action == \"handoff_done\"`，说明本窗口上下文已近上限并已自动创建新接力窗口，汇报交接结果并结束本窗口闭环；\n"
            f"   - 若收到 `done` 或 `stopped`，简短总结最终结果结束即可。"
        )

        configured_model = str(self.cfg.get("agy_ide_model") or self.cfg.get("agy_ui_model") or "auto").strip()
        resolved_model, model_src = resolve_agy_ide_model(
            configured_model,
            caller_conv_id=caller_conv_id,
            prefer_global_state=is_handoff,
        )
        req_body: dict[str, Any] = {
            "title": title,
            "model": resolved_model,
            "tags": tags,
            "prompt": [{"text": worker_prompt}],
        }
        if self.agy_project_id and self.agy_project_id != "outside-of-project":
            req_body["projectId"] = self.agy_project_id
        try:
            created = self._agy_conv_api("CreateConversation", req_body, timeout=20)
        except Exception as exc:
            if resolved_model != "pro" and model_src != "config":
                self.log_event(
                    "WARN",
                    f"CreateConversation rejected auto-detected model {resolved_model!r} ({model_src}): {exc}; retrying with 'pro'",
                )
                req_body["model"] = "pro"
                resolved_model = "pro"
                model_src = "fallback_after_error"
                created = self._agy_conv_api("CreateConversation", req_body, timeout=20)
            else:
                raise
        conv = created.get("conversation") or {}
        conv_id = str(conv.get("id") or "")
        if not conv_id:
            raise RuntimeError(f"CreateConversation returned no id: {created}")
        with self.lock:
            self.state["last_agy_conversation_id"] = conv_id
            self.state["ide_active_conv_id"] = conv_id
            self.state["ide_active_target_dir"] = norm_target
            self.state["ide_window_turns"] = 0
            self.state["ide_est_tokens"] = 0
            self._save_state()
        kind_tag = f"relay #{handoff_seq}" if is_handoff else "dedicated worker"
        self.log_event(
            "INFO",
            f"Spawned IDE {kind_tag} conversation {conv_id[:8]} (proj={proj_label}, model={resolved_model}[{model_src}], reason={reason})",
        )
        return conv_id

    def _spawn_ide_handoff_conversation(
        self,
        target_dir: str,
        last_task_id: str,
        receipt_path: Path,
        completion_seq: int,
        reason: str,
        prev_conv_id: str = "",
    ) -> str:
        return self.launch_ide_worker_window(
            target_dir=target_dir,
            completion_seq=completion_seq,
            reason=reason,
            is_handoff=True,
            last_task_id=last_task_id,
            receipt_path=receipt_path,
            caller_conv_id=prev_conv_id,
        )

    def claim_ide_task(self, task_id: str, conversation_id: str = "") -> dict[str, Any]:
        with self.lock:
            pending = self.state.get("ide_pending_task")
            if not pending:
                return {"ok": False, "error": "No task in READY_FOR_IDE state"}
            if task_id and pending.get("task_id") != task_id:
                return {"ok": False, "error": f"Pending IDE task is {pending.get('task_id')}, not {task_id}"}
            tid = str(pending["task_id"])
            cid = (conversation_id or "").strip()
            active_cid = str(self.state.get("ide_active_conv_id") or "").strip()
            if cid and active_cid and cid != active_cid:
                return {
                    "ok": False,
                    "error": f"Worker {cid[:8]} superseded by active worker {active_cid[:8]}; do not execute.",
                    "superseded": True,
                }
            if self.state.get("status") == "EXECUTING":
                existing = self.state.get("executing_task") or {}
                existing_cid = str(existing.get("conversation_id") or "").strip()
                if existing_cid and cid and existing_cid != cid:
                    return {
                        "ok": False,
                        "error": f"Task {tid} already claimed by {existing_cid[:8]}",
                        "already_claimed": True,
                    }
                if existing.get("task_id") == tid and (not cid or existing_cid == cid):
                    return {"ok": True, "task": pending, "status": self.get_public_status()}
            if cid and active_cid != cid:
                self.state["ide_active_conv_id"] = cid
                self.state["ide_window_turns"] = 0
            self.state["status"] = "EXECUTING"
            self.state["executing_task"] = {
                "task_id": tid,
                "slug": pending.get("slug", ""),
                "executor": "agy",
                "mode": "ide",
                "conversation_id": cid,
                "target_dir": pending.get("target_dir", ""),
                "started_at": _now_iso(),
                "started_ts": time.time(),
            }
            self._save_state()
        self.log_event("INFO", f"IDE conversation {cid[:8] or 'active'} claimed task {tid} (Round {pending.get('round_num')})")
        return {"ok": True, "task": pending, "status": self.get_public_status()}

    def submit_ide_task(
        self,
        task_id: str,
        status_override: str = "",
        conversation_id: str = "",
        est_tokens: int = 0,
        receipt_path_str: str = "",
        auto_handoff: bool = True,
    ) -> dict[str, Any]:
        with self.lock:
            pending = self.state.get("ide_pending_task") or {}
            exec_info = self.state.get("executing_task") or {}
            tid = (task_id or pending.get("task_id") or exec_info.get("task_id") or self.state.get("last_task_id") or "").strip()
            if not tid:
                return {"ok": False, "error": "task_id is required"}
            target_dir = str(pending.get("target_dir") or exec_info.get("target_dir") or self.state.get("last_target_dir") or "")
            task_type = str(pending.get("type") or "PLAN").upper()
            auto_continue = bool(pending.get("auto_continue", True))
            round_num = int(pending.get("round_num") or self.state.get("current_round") or 1)
            start_ts = float(exec_info.get("started_ts") or pending.get("ready_ts") or time.time())
            task_file = Path(pending["task_file"]) if pending.get("task_file") else (self.bus_dir / "01-inbox_from_gemini" / f"{tid}.md")
            cid = (conversation_id or exec_info.get("conversation_id") or self.state.get("ide_active_conv_id") or "").strip()
            if cid:
                if self.state.get("ide_active_conv_id") != cid:
                    self.state["ide_active_conv_id"] = cid
                    self.state["ide_window_turns"] = 1
                else:
                    self.state["ide_window_turns"] = int(self.state.get("ide_window_turns", 0)) + 1
                self.state["last_agy_conversation_id"] = cid
            else:
                self.state["ide_window_turns"] = int(self.state.get("ide_window_turns", 0)) + 1
            if est_tokens > 0:
                self.state["ide_est_tokens"] = int(est_tokens)
            self.state["ide_pending_task"] = None
            self.state["executing_task"] = None
            self.state["last_exec_seconds"] = round(max(0.0, time.time() - start_ts), 1)
            if self.state["status"] == "STOPPED" or self.state.get("paused") or self.stop_event.is_set():
                self._save_state()
                return {"ok": True, "next_action": "stopped", "completion_seq": int(self.state.get("completion_seq", 0))}
            self._save_state()

        receipt_path = Path(receipt_path_str) if receipt_path_str else (self.bus_dir / "02-outbox_from_agy" / f"{tid}-receipt.md")
        if not receipt_path.is_file():
            st_lbl = (status_override or "COMPLETED").upper()
            receipt_path.write_text(
                f"# {tid} 执行回执（IDE 同窗模式自动补录）\n\n- **执行端**：AGY (IDE)\n- **状态**：{st_lbl}\n- **阻塞 / 待拍板项**：\n- None\n",
                encoding="utf-8",
            )
        self.log_event("INFO", f"Task {tid} finished via AGY(IDE-LOOP) ({time.time() - start_ts:.1f}s, ide_turns={self.state['ide_window_turns']}, est_tok={self.state['ide_est_tokens']})")

        task_stub = {
            "task_id": tid,
            "path": task_file,
            "type": task_type,
            "auto_continue": auto_continue,
            "target_dir": target_dir,
        }
        outcome = self._finalize_task_execution(
            task=task_stub,
            executor="agy",
            round_num=round_num,
            start_ts=start_ts,
            receipt_path=receipt_path,
            returncode=0 if (status_override or "COMPLETED").upper() != "FAILED" else 1,
            status_override=status_override,
        )

        with self.lock:
            comp_seq = int(self.state.get("completion_seq", 0))
            ide_turns = int(self.state.get("ide_window_turns", 0))
            max_ide_turns = int(self.cfg.get("max_ide_window_turns", 6))
            ide_tok = int(self.state.get("ide_est_tokens", 0))
            max_ide_tok = int(self.cfg.get("ide_max_context_tokens", 180000))

        if outcome != "enqueued_next":
            return {
                "ok": True,
                "task_id": tid,
                "outcome": outcome,
                "next_action": "stopped_or_done",
                "ide_rollover": False,
                "handoff_conv_id": "",
                "completion_seq": comp_seq,
                "ide_window_turns": ide_turns,
                "ide_est_tokens": ide_tok,
            }

        rollover_reasons: list[str] = []
        if ide_turns >= max_ide_turns:
            rollover_reasons.append(f"ide_turns={ide_turns}/{max_ide_turns}")
        if ide_tok >= max_ide_tok:
            rollover_reasons.append(f"ide_tokens={ide_tok}/{max_ide_tok}")
        need_ide_rollover = bool(rollover_reasons)
        handoff_conv_id = ""
        handoff_error = ""
        if need_ide_rollover and auto_handoff:
            try:
                handoff_conv_id = self._spawn_ide_handoff_conversation(
                    target_dir=target_dir,
                    last_task_id=tid,
                    receipt_path=receipt_path,
                    completion_seq=comp_seq,
                    reason=", ".join(rollover_reasons),
                    prev_conv_id=cid,
                )
            except Exception as exc:
                handoff_error = str(exc)
                self.log_event("WARN", f"IDE auto-handoff failed ({exc}); staying in current IDE window")

        return {
            "ok": True,
            "task_id": tid,
            "outcome": outcome,
            "next_action": "handoff_done" if handoff_conv_id else "wait_next",
            "ide_rollover": need_ide_rollover,
            "rollover_reason": ", ".join(rollover_reasons),
            "handoff_conv_id": handoff_conv_id,
            "handoff_error": handoff_error,
            "completion_seq": comp_seq,
            "ide_window_turns": ide_turns,
            "max_ide_window_turns": max_ide_turns,
            "ide_est_tokens": ide_tok,
            "ide_max_context_tokens": max_ide_tok,
        }

    def _execute_task(self, task: dict[str, Any]) -> None:
        task_id = task["task_id"]
        executor = task["executor"] if task["executor"] in {"agy", "dsh"} else self.cfg.get("default_executor", "agy")
        target_dir = task["target_dir"]
        cwd = Path(target_dir) if target_dir and Path(target_dir).is_dir() else self.bus_dir

        start_ts = time.time()
        timeout = int(self.cfg.get("exec_timeout_seconds", 900))
        returncode = -1
        stdout_text = ""
        stderr_text = ""
        cmd_desc = ""
        reused_cache = False
        cache_note = ""
        denied_actions: list[Any] = []

        with self.lock:
            if self.state["status"] == "STOPPED" or self.state.get("paused") or self.stop_event.is_set():
                return
            self.state["status"] = "EXECUTING"
            self.state["current_round"] += 1
            self.state["fetch_count_this_round"] = 0
            self.state["last_task_id"] = task_id
            if target_dir:
                self.state["last_target_dir"] = target_dir
            self.state["pending_approval"] = None
            self.state["pause_reason"] = ""
            round_num = self.state["current_round"]
            self._save_state()

        prompt = self._build_executor_prompt(task, executor)
        reusable_sid = self.get_reusable_local_session(target_dir, executor)

        active_sid = reusable_sid
        for attempt in range(2):
            with self.lock:
                if self.state["status"] == "STOPPED" or self.state.get("paused") or self.stop_event.is_set():
                    return
            cmd, stdin_payload = self.build_executor_cmd(executor, prompt, resume_session_id=active_sid)
            cmd_desc = str(cmd)
            if active_sid:
                self.log_event("INFO", f"Round {round_num}: resuming cached {executor.upper()} session {active_sid[:8]} for {task_id}")
            else:
                self.log_event("INFO", f"Round {round_num}: starting fresh {executor.upper()} CLI session for {task_id} (cwd={cwd})")
            proc: subprocess.Popen[str] | None = None
            try:
                proc = subprocess.Popen(
                    cmd,
                    cwd=str(cwd),
                    stdin=subprocess.PIPE if stdin_payload is not None else subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                )
                with self.lock:
                    self.current_proc = proc
                    self.state["executing_task"] = {
                        "task_id": task_id,
                        "slug": str((task.get("meta") or {}).get("slug") or ""),
                        "executor": executor,
                        "mode": "cli",
                        "target_dir": target_dir,
                        "pid": proc.pid,
                        "started_at": _now_iso(),
                        "started_ts": start_ts,
                    }
                    self._save_state()
                stdout_text, stderr_text = proc.communicate(input=stdin_payload, timeout=timeout)
                returncode = proc.returncode if proc.returncode is not None else -1
                stdout_text = stdout_text or ""
                stderr_text = stderr_text or ""
            except subprocess.TimeoutExpired:
                self._terminate_process_tree(proc)
                try:
                    out_part, _ = proc.communicate(timeout=5) if proc else ("", "")
                except Exception:
                    out_part = ""
                returncode = 124
                stdout_text = out_part or ""
                stderr_text = f"Execution timed out after {timeout}s"
                break
            except Exception as exc:
                returncode = 127
                stderr_text = f"Failed to spawn {executor}: {exc}"
                break
            finally:
                with self.lock:
                    if self.current_proc is proc:
                        self.current_proc = None

            with self.lock:
                if self.state["status"] == "STOPPED" or self.state.get("paused") or self.stop_event.is_set():
                    break

            # If cached session was deleted/invalid, clear and retry once on a fresh CLI session
            if (
                attempt == 0
                and active_sid
                and returncode != 0
                and re.search(r"not found|no such conversation|unknown conversation|unknown session", stderr_text + "\n" + stdout_text, re.IGNORECASE)
            ):
                self.log_event("WARN", f"Cached {executor.upper()} session {active_sid[:8]} not found; retrying fresh")
                self.clear_local_session(target_dir, executor)
                active_sid = ""
                continue

            if executor == "agy":
                parsed_out = self.parse_agy_json_output(stdout_text)
                raw_denied = parsed_out.get("denied_actions")
                if isinstance(raw_denied, list) and raw_denied:
                    denied_actions = raw_denied
                returned_cid = str(parsed_out.get("conversation_id") or active_sid or "")
                if returned_cid:
                    self.record_local_session(target_dir, "agy", returned_cid, increment=True)
                    with self.lock:
                        self.state["last_agy_conversation_id"] = returned_cid
                if active_sid and returned_cid == active_sid:
                    reused_cache = True
                usage = parsed_out.get("usage") or {}
                if usage:
                    cr = int(usage.get("cache_read_tokens") or 0)
                    inp = int(usage.get("input_tokens") or 0)
                    denom = inp + cr if cr > inp else inp
                    pct = int((cr * 100) / denom) if denom > 0 else 0
                    cache_note = f", cache_read={cr}/{denom} ({pct}%)"
                    with self.lock:
                        self.state["last_cache_pct"] = pct
                if parsed_out.get("response"):
                    stdout_text = str(parsed_out["response"])
            elif executor == "dsh":
                dsh_sid = self.parse_dsh_session_id(stdout_text, stderr_text)
                if dsh_sid:
                    self.record_local_session(target_dir, "dsh", dsh_sid, increment=True)
                    if active_sid and dsh_sid == active_sid:
                        reused_cache = True
                elif active_sid:
                    self.record_local_session(target_dir, "dsh", active_sid, increment=True)
                else:
                    self.log_event("INFO", f"DSH task {task_id} did not emit a reusable session_id; skipping session cache")
            break

        exec_log = self.bus_dir / "logs" / f"exec_{task_id}_{datetime.now().strftime('%H%M%S')}.log"
        exec_log.write_text(
            f"CMD: {cmd_desc}\nCWD: {cwd}\nEXIT: {returncode}\n\n=== STDOUT ===\n{stdout_text}\n\n=== STDERR ===\n{stderr_text}\n",
            encoding="utf-8",
        )

        # Guard: if emergency_stop() or pause() happened during execution, do NOT overwrite state or enqueue next round!
        elapsed_s = round(time.time() - start_ts, 1)
        with self.lock:
            self.state["executing_task"] = None
            self.state["last_exec_seconds"] = elapsed_s
            if self.state["status"] == "STOPPED" or self.state.get("paused") or self.stop_event.is_set():
                self._save_state()
                self.log_event("WARN", f"Task {task_id} interrupted by stop/pause; skipping receipt & next-round enqueue")
                return
            self._save_state()

        mode_tag = "CLI-CACHE" if reused_cache else "CLI"
        self.log_event(
            "INFO",
            f"Task {task_id} finished via {executor.upper()}({mode_tag}) exit={returncode} ({time.time() - start_ts:.1f}s{cache_note})",
        )

        receipt_path = self.bus_dir / "02-outbox_from_agy" / f"{task_id}-receipt.md"
        if not receipt_path.is_file():
            stderr_denied = bool(
                re.search(
                    r"auto-denied|no output produced|permission check failed|user denied permission",
                    stderr_text,
                    re.IGNORECASE,
                )
            )
            if denied_actions or stderr_denied:
                status_label = "BLOCKED"
                block_items: list[str] = []
                if denied_actions:
                    block_items.append(
                        f"- {executor.upper()} 无头执行触发权限拒签（denied_actions={json.dumps(denied_actions, ensure_ascii=False)}），需人工确认或调整权限范围。"
                    )
                if stderr_denied:
                    block_items.append(
                        f"- {executor.upper()} 未产出正式回执且标准错误提示权限拒绝/无输出（auto-denied / no output produced）。"
                    )
            elif returncode == 0:
                status_label = "COMPLETED"
                block_items = ["- None"]
            else:
                status_label = "FAILED"
                block_items = [f"- {executor.upper()} 未生成标准回执且退出码为 {returncode}"]

            fallback_md = "\n".join([
                f"# {task_id} 执行回执（守护进程自动补录）",
                "",
                f"- **执行端**：{executor.upper()}",
                f"- **状态**：{status_label}",
                f"- **退出码**：`{returncode}`",
                f"- **执行日志**：`{exec_log}`",
                "",
                "## 执行输出摘录",
                "```text",
                (stdout_text[-3500:] if stdout_text else "(empty stdout)").strip(),
                "```",
                "",
                "## 错误输出摘录",
                "```text",
                (stderr_text[-2500:] if stderr_text else "(empty stderr)").strip(),
                "```",
                "",
                "## 阻塞 / 待拍板项",
                *block_items,
            ])
            receipt_path.write_text(fallback_md, encoding="utf-8")
        elif denied_actions:
            self.log_event(
                "WARN",
                f"Task {task_id} wrote receipt but also reported denied_actions: {json.dumps(denied_actions, ensure_ascii=False)}",
            )

        self._finalize_task_execution(
            task=task,
            executor=executor,
            round_num=round_num,
            start_ts=start_ts,
            receipt_path=receipt_path,
            returncode=returncode,
        )

    def _finalize_task_execution(
        self,
        task: dict[str, Any],
        executor: str,
        round_num: int,
        start_ts: float,
        receipt_path: Path,
        returncode: int = 0,
        status_override: str = "",
    ) -> str:
        """Shared post-execution finalizer for both CLI and IDE-loop modes."""
        task_id = task["task_id"]
        target_dir = task.get("target_dir") or ""

        mirror_to_drive(receipt_path, self.bus_dir, self.cfg)

        if task["path"].exists():
            bridge_inbox.cmd_archive(self.bus_dir, task_id)

        receipt_text = receipt_path.read_text(encoding="utf-8", errors="replace")
        r_status = (status_override.upper() if status_override else self._detect_receipt_status(receipt_text, returncode))

        # Deterministically refresh target_dir snapshot and dedupe semantically (ignoring '- Generated:' line)
        snaps_dir = self.bus_dir / "03-context_snapshots"
        updated_snaps: list[str] = []
        prev_hashes = dict(self.state.get("last_sent_snapshot_hashes", {}))
        if target_dir and Path(target_dir).is_dir():
            target_path = Path(target_dir).resolve()
            snap_name = f"{target_path.name or 'workspace'}_snapshot.md"
            target_snap = snaps_dir / snap_name
            try:
                pack_context.pack(target_path, target_snap, [], 120, 1500, 200)
            except Exception as exc:
                self.log_event("WARN", f"Deterministic snapshot refresh failed for {target_dir}: {exc}")
            if target_snap.is_file():
                cur_hash = pack_context.snapshot_content_sha256(target_snap)
                if prev_hashes.get(target_snap.name) != cur_hash:
                    updated_snaps.append(str(target_snap))
                    mirror_to_drive(target_snap, self.bus_dir, self.cfg)
                else:
                    self.log_event("INFO", f"Skipped unchanged snapshot {target_snap.name} (semantic context dedupe)")
        elif snaps_dir.exists():
            for sf in sorted(snaps_dir.glob("*_snapshot.md"), key=lambda p: p.stat().st_mtime, reverse=True):
                if sf.stat().st_mtime >= start_ts - 2:
                    cur_hash = pack_context.snapshot_content_sha256(sf)
                    if prev_hashes.get(sf.name) != cur_hash:
                        updated_snaps.append(str(sf))
                        mirror_to_drive(sf, self.bus_dir, self.cfg)
                    else:
                        self.log_event("INFO", f"Skipped unchanged snapshot {sf.name} (semantic context dedupe)")
                    break

        with self.lock:
            if self.state["status"] == "STOPPED" or self.state.get("paused") or self.stop_event.is_set():
                return "stopped"
            self.approved_tasks.discard(task_id)
            if r_status == "FAILED":
                self.state["consecutive_failures"] += 1
            else:
                self.state["consecutive_failures"] = 0

            max_fail = int(self.cfg.get("max_consecutive_failures", 2))
            max_rounds = int(self.cfg.get("max_rounds", 5))

            if r_status == "BLOCKED":
                self.state["status"] = "PAUSED_HUMAN"
                self.state["paused"] = True
                self.state["pause_reason"] = f"任务 {task_id} 返回 BLOCKED，需要人工处理。"
                self._save_state()
                self._record_completion(
                    kind="blocked",
                    title=f"任务阻塞：{task_id}",
                    summary=self.state["pause_reason"],
                    task_id=task_id,
                    level="warn",
                )
                return "blocked"

            if self.state["consecutive_failures"] >= max_fail:
                self.state["status"] = "PAUSED_HUMAN"
                self.state["paused"] = True
                self.state["pause_reason"] = f"连续失败 {self.state['consecutive_failures']} 次（最近 {task_id}），已熔断暂停。"
                self._save_state()
                self._record_completion(
                    kind="failed_circuit",
                    title="Gemini Bridge 连续失败熔断",
                    summary=self.state["pause_reason"],
                    task_id=task_id,
                    level="warn",
                )
                return "failed_circuit"

            if not task["auto_continue"] or task["type"] == "FINAL":
                self.state["status"] = "IDLE"
                self._save_state()
                self.log_event("INFO", f"Task {task_id} completed with auto_continue=false; loop stopped cleanly")
                self._record_completion(
                    kind="done",
                    title=f"任务 {task_id} 已完成",
                    summary=f"状态: {r_status}，本阶段结束。",
                    task_id=task_id,
                    level="info",
                )
                return "done"

            if self.state["current_round"] >= max_rounds:
                self.state["status"] = "IDLE"
                self.state["pause_reason"] = f"已完成第 {self.state['current_round']}/{max_rounds} 轮，等待人工确认下一阶段。"
                self._save_state()
                self._record_completion(
                    kind="round_limit",
                    title="Gemini Bridge 达到轮次上限",
                    summary=f"任务 {task_id} 已完成（{r_status}），已自动停步。",
                    task_id=task_id,
                    level="info",
                )
                return "round_limit"

            need_rollover = self._should_proactive_rollover()
            attachments = [str(receipt_path), *updated_snaps]
            next_prompt = (
                f"[BRIDGE AUTO · ROUND {round_num}] 本地 {executor.upper()} 已执行任务 `{task_id}`，状态：`{r_status}`。\n"
                f"已附加执行回执 `{receipt_path.name}`"
                + (f" 与刷新快照 `{Path(updated_snaps[0]).name}`" if updated_snaps else "（快照未变化，已自动去重节省上下文）")
                + "。\n请审阅回执与最新快照："
                + ("若仍有未通过项或新发现问题，请只输出精炼 `[[[BRIDGE_TASK]]]`（`type: PLAN`，汇报问题与逐文件修改方案，**不要输出全量源码或 apply.py 脚本**）；"
                   if r_status != "COMPLETED"
                   else "请做复核验收：如还需后续优化请输出精炼 `[[[BRIDGE_TASK]]]`（`type: PLAN`，只列问题与修改方案，不吐整文件代码）；")
                + "若全部验收通过请输出 `[[[BRIDGE_DONE]]]` 总结收官（末尾务必独占一行附 `[[[BRIDGE_END]]]`）。"
            )
            # Enqueue next job / trigger rollover BEFORE transitioning status to IDLE so `bridge_ctl wait` sees zero IDLE gap
            if need_rollover:
                self.trigger_rollover(next_prompt=next_prompt, next_attachments=attachments, reason="context_budget_threshold")
            else:
                self.enqueue_web_job(
                    prompt=next_prompt,
                    attachments=attachments,
                    source=f"receipt:{task_id}",
                    executor=executor,
                    target_dir=target_dir,
                )
            self.state["status"] = "IDLE"
            self._save_state()
            return "enqueued_next"

    @staticmethod
    def _detect_receipt_status(text: str, returncode: int) -> str:
        m = re.search(r"(?i)(?:状态|status)\s*(?:\*\*|`)?\s*[:：]\s*(?:\*\*|`)?\s*(COMPLETED|PARTIAL|FAILED|BLOCKED)", text)
        if m:
            return m.group(1).upper()
        return "COMPLETED" if returncode == 0 else "FAILED"

    # ── Control operations ──────────────────────────────────────────────────

    def pause(self, reason: str = "用户手动暂停") -> dict[str, Any]:
        with self.lock:
            self.state["paused"] = True
            self.state["status"] = "PAUSED_HUMAN"
            self.state["pause_reason"] = reason
            self._save_state()
        self.log_event("INFO", f"Bridge paused: {reason}")
        return self.get_public_status()

    def resume(self, reset_round: bool = False) -> dict[str, Any]:
        with self.lock:
            self.state["paused"] = False
            self.state["pause_reason"] = ""
            if reset_round:
                self.state["current_round"] = 0
                self.state["consecutive_failures"] = 0
            if self.state["status"] in {"PAUSED_HUMAN", "STOPPED"}:
                self.state["status"] = "IDLE"
            self._save_state()
        self.log_event("INFO", f"Bridge resumed (reset_round={reset_round})")
        self.inbox_wake.set()
        return self.get_public_status()

    def emergency_stop(self) -> dict[str, Any]:
        proc_to_kill: subprocess.Popen[str] | None = None
        with self.lock:
            proc_to_kill = self.current_proc
            self.state["paused"] = True
            self.state["status"] = "STOPPED"
            self.state["active_job"] = None
            self.state["ide_pending_task"] = None
            self.state["executing_task"] = None
            self.state["deferred_after_rollover"] = None
            self.state["pause_reason"] = "用户触发急停"
            for folder in (self._pending_dir(), self._inflight_dir()):
                if folder.exists():
                    for p in folder.glob("*.json"):
                        shutil.move(str(p), str(self._failed_dir() / f"cancelled_{p.name}"))
            self._save_state()
        if proc_to_kill is not None:
            self._terminate_process_tree(proc_to_kill)
        self.log_event("WARN", "EMERGENCY STOP triggered; terminated active subprocess & cleared pending/inflight queues")
        return self.get_public_status()

    def approve_pending(self) -> dict[str, Any]:
        with self.lock:
            pending = self.state.get("pending_approval")
            if not pending:
                return {"ok": False, "error": "No task pending approval"}
            tid = pending["task_id"]
            self.approved_tasks.add(tid)
            if any(f.get("rule") == "max_rounds_reached" for f in pending.get("findings", [])):
                self.state["current_round"] = 0
            self.state["pending_approval"] = None
            self.state["paused"] = False
            self.state["pause_reason"] = ""
            self.state["status"] = "IDLE"
            self._save_state()
        self.log_event("INFO", f"User APPROVED task {tid}")
        self.inbox_wake.set()
        return {"ok": True, "approved_task_id": tid, "status": self.get_public_status()}

    def reject_pending(self, reason: str = "用户驳回高危任务") -> dict[str, Any]:
        with self.lock:
            pending = self.state.get("pending_approval")
            if not pending:
                return {"ok": False, "error": "No task pending approval"}
            tid = pending["task_id"]
            self.rejected_tasks.add(tid)
            self.state["pending_approval"] = None
            self.state["paused"] = False
            self.state["pause_reason"] = ""
            self.state["status"] = "IDLE"
            self._save_state()
        bridge_inbox.cmd_archive(self.bus_dir, tid)
        self.log_event("WARN", f"User REJECTED task {tid}: {reason}")
        return {"ok": True, "rejected_task_id": tid, "status": self.get_public_status()}

    def get_public_status(self) -> dict[str, Any]:
        with self.lock:
            inbox_count = len(list((self.bus_dir / "01-inbox_from_gemini").glob("*.md")))
            pending_web = len(self.list_pending_jobs())
            inflight_web = len(list(self._inflight_dir().glob("*.json"))) if self._inflight_dir().exists() else 0
            return {
                "ok": True,
                "bus_dir": str(self.bus_dir),
                "status": self.state["status"],
                "paused": self.state["paused"],
                "pause_reason": self.state.get("pause_reason", ""),
                "current_round": self.state["current_round"],
                "max_rounds": self.cfg.get("max_rounds", 5),
                "session_turns": self.state.get("session_turns", 0),
                "max_session_turns": self.cfg.get("max_session_turns", 12),
                "session_est_tokens": int(self.state.get("session_est_chars", 0)) // 3,
                "max_session_tokens": int(self.cfg.get("max_session_chars", 1_200_000)) // 3,
                "gem_url": self.cfg.get("gem_url", ""),
                "default_executor": self.cfg.get("default_executor", "agy"),
                "agy_dispatch_mode": ("ide" if (self.cfg.get("agy_dispatch_mode") or "cli").lower() in {"ide", "ui"} else "cli"),
                "agy_ide_ready": bool(self.agy_ls_address and self.agy_csrf_token),
                "ide_dedicated_window": bool(self.cfg.get("ide_dedicated_window", True)),
                "reuse_local_session": bool(self.cfg.get("reuse_local_session", True)),
                "local_sessions_count": len(self.state.get("project_sessions") or {}),
                "last_agy_conversation_id": self.state.get("last_agy_conversation_id", ""),
                "last_cache_pct": self.state.get("last_cache_pct"),
                "last_exec_seconds": self.state.get("last_exec_seconds"),
                "inbox_count": inbox_count,
                "pending_web_jobs": pending_web,
                "inflight_web_jobs": inflight_web,
                "active_job": self.state.get("active_job"),
                "executing_task": self.state.get("executing_task"),
                "ide_pending_task": self.state.get("ide_pending_task"),
                "ide_window_turns": int(self.state.get("ide_window_turns", 0)),
                "max_ide_window_turns": int(self.cfg.get("max_ide_window_turns", 6)),
                "ide_est_tokens": int(self.state.get("ide_est_tokens", 0)),
                "ide_max_context_tokens": int(self.cfg.get("ide_max_context_tokens", 180000)),
                "ide_handoff_seq": int(self.state.get("ide_handoff_seq", 0)),
                "ide_active_conv_id": self.state.get("ide_active_conv_id", ""),
                "deferred_after_rollover": bool(self.state.get("deferred_after_rollover")),
                "pending_approval": self.state.get("pending_approval"),
                "bound_tab": self.state.get("bound_tab"),
                "completion_seq": int(self.state.get("completion_seq", 0)),
                "last_completion": self.state.get("last_completion"),
                "last_task_id": self.state.get("last_task_id", ""),
                "recent_events": self.state.get("recent_events", [])[-15:],
                "started_at": self.state.get("started_at", ""),
                "updated_at": self.state.get("updated_at"),
            }


def make_handler(ctrl: BridgeController):
    class BridgeHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        timeout = 15.0

        def log_message(self, fmt: str, *args: Any) -> None:
            pass

        def _origin_allowed(self) -> str:
            origin = self.headers.get("Origin", "")
            if origin.startswith(("chrome-extension://", "extension://", "moz-extension://", "http://127.0.0.1", "http://localhost")):
                return origin
            return ""

        def _send_json(self, code: int, payload: dict[str, Any]) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            allowed = self._origin_allowed()
            if allowed:
                self.send_header("Access-Control-Allow-Origin", allowed)
                self.send_header("Access-Control-Allow-Private-Network", "true")
                self.send_header("Vary", "Origin")
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            if self.close_connection:
                self.send_header("Connection", "close")
            self.end_headers()
            try:
                self.wfile.write(raw)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError):
                self.close_connection = True

        def _check_auth(self) -> bool:
            token = self.headers.get("X-Bridge-Token", "")
            expected = str(ctrl.cfg.get("token", ""))
            if not token or not expected or not hmac.compare_digest(token, expected):
                self._send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "Invalid or missing X-Bridge-Token"})
                return False
            return True

        def _read_json(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0") or "0")
            if length <= 0:
                return {}
            if length > MAX_REQUEST_BODY_BYTES:
                raise PayloadTooLargeError(f"Content-Length {length} exceeds {MAX_REQUEST_BODY_BYTES} bytes limit")
            body = self.rfile.read(length)
            return json.loads(body.decode("utf-8", errors="replace"))

        def do_OPTIONS(self) -> None:
            self.send_response(HTTPStatus.NO_CONTENT)
            allowed = self._origin_allowed()
            if allowed:
                self.send_header("Access-Control-Allow-Origin", allowed)
                self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
                self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Bridge-Token")
                self.send_header("Access-Control-Allow-Private-Network", "true")
                self.send_header("Access-Control-Max-Age", "600")
                self.send_header("Vary", "Origin")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_GET(self) -> None:
            path = urlparse(self.path).path
            if path == "/api/ping":
                self._send_json(HTTPStatus.OK, {"ok": True, "service": "gemini-bridge-v2", "pid": os.getpid()})
                return
            if not self._check_auth():
                return
            if path in {"/api/health", "/api/ctl/status"}:
                qs = parse_qs(urlparse(self.path).query)
                wcid = (qs.get("worker_conv") or [""])[0].strip()
                if wcid:
                    with ctrl.lock:
                        ctrl.ide_worker_heartbeats[wcid] = time.time()
                self._send_json(HTTPStatus.OK, ctrl.get_public_status())
                return
            if path == "/api/ext/poll":
                job = ctrl.claim_next_web_job()
                self._send_json(HTTPStatus.OK, {"ok": True, "job": job, "status": ctrl.state["status"], "paused": ctrl.state["paused"]})
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": f"Unknown path: {path}"})

        def do_POST(self) -> None:
            path = urlparse(self.path).path
            if not self._check_auth():
                return
            try:
                data = self._read_json()
            except PayloadTooLargeError as exc:
                self.close_connection = True
                self._send_json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"ok": False, "error": str(exc)})
                return
            except Exception as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": f"Bad JSON: {exc}"})
                return

            if path == "/api/ext/status":
                self._send_json(HTTPStatus.OK, ctrl.update_extension_status(data))
                return
            if path == "/api/ext/reply":
                res = ctrl.handle_web_reply(data)
                self._send_json(HTTPStatus.OK, res)
                return
            if path == "/api/ctl/enqueue":
                prompt = str(data.get("prompt") or "").strip()
                if not prompt:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "prompt is required"})
                    return
                job = ctrl.enqueue_web_job(
                    prompt=prompt,
                    attachments=data.get("attachments") or [],
                    source=str(data.get("source") or "ctl"),
                    executor=str(data.get("executor") or ""),
                    reset_round=bool(data.get("reset_round", False)),
                    target_dir=str(data.get("target_dir") or ""),
                    job_kind=str(data.get("job_kind") or "normal"),
                    new_chat=bool(data.get("new_chat", False)),
                    new_chat_url=str(data.get("new_chat_url") or ""),
                )
                self._send_json(
                    HTTPStatus.OK,
                    {"ok": True, "job": job, "completion_seq": int(ctrl.state.get("completion_seq", 0))},
                )
                return
            if path == "/api/ctl/rollover":
                res = ctrl.trigger_rollover(
                    next_prompt=str(data.get("prompt") or ""),
                    next_attachments=data.get("attachments") or [],
                    reason=str(data.get("reason") or "manual"),
                )
                self._send_json(HTTPStatus.OK, res)
                return
            if path == "/api/ctl/config":
                with ctrl.lock:
                    changed = False
                    if "gem_url" in data:
                        ctrl.cfg["gem_url"] = str(data["gem_url"]).strip()
                        changed = True
                    if "agy_dispatch_mode" in data:
                        mode = str(data["agy_dispatch_mode"]).strip().lower()
                        if mode == "ui":
                            mode = "ide"
                        if mode in {"cli", "ide"}:
                            ctrl.cfg["agy_dispatch_mode"] = mode
                            changed = True
                            if mode == "cli" and ctrl.state.get("status") == "READY_FOR_IDE":
                                ctrl.state["status"] = "IDLE"
                                ctrl.state["ide_pending_task"] = None
                                ctrl._save_state()
                                ctrl.inbox_wake.set()
                            ctrl.log_event("INFO", f"Switched AGY dispatch mode -> {mode.upper()}")
                    if "agy_ide_model" in data or "agy_ui_model" in data:
                        ctrl.cfg["agy_ide_model"] = str(data.get("agy_ide_model") or data.get("agy_ui_model") or "auto").strip() or "auto"
                        changed = True
                    if changed:
                        save_config(ctrl.cfg, ctrl.bus_dir)
                self._send_json(HTTPStatus.OK, ctrl.get_public_status())
                return
            if path == "/api/ctl/ide-launch-worker":
                try:
                    cid = ctrl.launch_ide_worker_window(
                        target_dir=str(data.get("target_dir") or ctrl.state.get("last_target_dir") or ""),
                        completion_seq=int(data.get("completion_seq") if data.get("completion_seq") is not None else ctrl.state.get("completion_seq", 0)),
                        reason=str(data.get("reason") or "dedicated_worker"),
                        is_handoff=False,
                        caller_conv_id=str(data.get("caller_conversation_id") or "").strip(),
                    )
                    self._send_json(HTTPStatus.OK, {"ok": True, "conversation_id": cid})
                except Exception as exc:
                    self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"ok": False, "error": str(exc)})
                return
            if path == "/api/ctl/ide-claim":
                res = ctrl.claim_ide_task(
                    task_id=str(data.get("task_id") or ""),
                    conversation_id=str(data.get("conversation_id") or ""),
                )
                self._send_json(HTTPStatus.OK if res.get("ok") else HTTPStatus.CONFLICT, res)
                return
            if path == "/api/ctl/ide-submit":
                res = ctrl.submit_ide_task(
                    task_id=str(data.get("task_id") or ""),
                    status_override=str(data.get("status") or ""),
                    conversation_id=str(data.get("conversation_id") or ""),
                    est_tokens=int(data.get("est_tokens") or 0),
                    receipt_path_str=str(data.get("receipt_path") or ""),
                    auto_handoff=bool(data.get("auto_handoff", True)),
                )
                self._send_json(HTTPStatus.OK if res.get("ok") else HTTPStatus.BAD_REQUEST, res)
                return
            if path == "/api/ctl/agy-session":
                with ctrl.lock:
                    if data.get("ls_address"):
                        ctrl.agy_ls_address = str(data["ls_address"]).strip()
                    if data.get("csrf_token"):
                        ctrl.agy_csrf_token = str(data["csrf_token"]).strip()
                    if "project_id" in data:
                        ctrl.agy_project_id = str(data["project_id"] or "").strip()
                self._send_json(HTTPStatus.OK, {"ok": True, "agy_ide_ready": bool(ctrl.agy_ls_address and ctrl.agy_csrf_token)})
                return
            if path == "/api/ctl/pause":
                self._send_json(HTTPStatus.OK, ctrl.pause(str(data.get("reason") or "手动暂停")))
                return
            if path == "/api/ctl/resume":
                self._send_json(HTTPStatus.OK, ctrl.resume(bool(data.get("reset_round", False))))
                return
            if path == "/api/ctl/stop":
                self._send_json(HTTPStatus.OK, ctrl.emergency_stop())
                return
            if path == "/api/ctl/approve":
                self._send_json(HTTPStatus.OK, ctrl.approve_pending())
                return
            if path == "/api/ctl/reject":
                self._send_json(HTTPStatus.OK, ctrl.reject_pending(str(data.get("reason") or "用户驳回")))
                return
            if path == "/api/ctl/reset-rounds":
                with ctrl.lock:
                    ctrl.state["current_round"] = 0
                    ctrl.state["consecutive_failures"] = 0
                    ctrl._save_state()
                self._send_json(HTTPStatus.OK, ctrl.get_public_status())
                return
            if path == "/api/ctl/reset-local":
                ctrl.clear_local_session(str(data.get("target_dir") or ""), str(data.get("executor") or ""))
                ctrl.log_event("INFO", "Cleared cached local AGY/DSH project sessions")
                self._send_json(HTTPStatus.OK, ctrl.get_public_status())
                return
            if path == "/api/ctl/shutdown":
                ctrl.log_event("INFO", "Graceful shutdown requested via /api/ctl/shutdown")
                ctrl.stop_event.set()
                ctrl.inbox_wake.set()
                self.close_connection = True
                self._send_json(HTTPStatus.OK, {"ok": True, "action": "shutting_down", "pid": os.getpid()})
                threading.Thread(target=self.server.shutdown, daemon=True).start()
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": f"Unknown path: {path}"})

    return BridgeHandler


def main() -> int:
    parser = argparse.ArgumentParser(description="Gemini Bridge v2 local auto-relay daemon")
    parser.add_argument("--bus", type=Path, default=DEFAULT_BUS_DIR, help="Bridge bus directory")
    parser.add_argument("--host", type=str, default="", help="Override listen host (default 127.0.0.1)")
    parser.add_argument("--port", type=int, default=0, help="Override listen port (default 18765)")
    args = parser.parse_args()

    _configure_headless_stdio(args.bus / "logs")
    ctrl = BridgeController(args.bus)
    host = args.host or ctrl.cfg.get("host", "127.0.0.1")
    port = args.port or int(ctrl.cfg.get("port", 18765))

    try:
        server = BridgeHTTPServer((host, port), make_handler(ctrl))
    except OSError as exc:
        existing = _probe_existing_bridge_ping(host, port)
        if existing:
            print(
                f"[INFO] Gemini Bridge v2 daemon already running on http://{host}:{port} "
                f"(pid={existing.get('pid', '?')}); skipping duplicate start.",
                flush=True,
            )
            return 0
        print(f"[ERROR] Failed to bind http://{host}:{port}: {exc}", file=sys.stderr, flush=True)
        return 1
    pid_file = ctrl.bus_dir / "daemon.pid"
    my_pid = str(os.getpid())
    atomic_write_text(pid_file, my_pid, encoding="utf-8")

    worker = threading.Thread(target=ctrl.inbox_worker_loop, name="inbox-dispatcher", daemon=True)
    worker.start()

    def _shutdown(signum: int, _frame: Any) -> None:
        ctrl.log_event("INFO", f"Received signal {signum}; shutting down")
        ctrl.stop_event.set()
        ctrl.inbox_wake.set()
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGINT, _shutdown)
    signal.signal(signal.SIGTERM, _shutdown)

    ctrl.log_event(
        "INFO",
        f"Gemini Bridge v2 daemon listening on http://{host}:{port} (bus={ctrl.bus_dir}, default_executor={ctrl.cfg['default_executor']})",
    )
    print(f"PAIR_TOKEN={ctrl.cfg['token']}", flush=True)

    try:
        server.serve_forever(poll_interval=0.5)
    finally:
        ctrl.stop_event.set()
        ctrl.inbox_wake.set()
        server.server_close()
        remove_own_pid_file(pid_file, my_pid)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
