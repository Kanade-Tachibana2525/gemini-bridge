#!/usr/bin/env python3
"""Shared constants, config, line-anchored protocol parser, security auditor, and Windows toast helper for Gemini Bridge v2."""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

DEFAULT_BUS_DIR = Path(os.environ.get("GEMINI_BRIDGE_BUS", r"D:\gemini-bridge-bus"))
LEGACY_DRIVE_DIR = Path(r"G:\我的云端硬盘\Gemini_Work\_bridge")

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 18765

SUBDIRS = (
    "01-inbox_from_gemini",
    "02-outbox_from_agy",
    "03-context_snapshots",
    "04-web_queue/pending",
    "04-web_queue/inflight",
    "04-web_queue/sent",
    "04-web_queue/failed",
    "99-archive",
    "logs",
)

TASK_ID_RE = re.compile(r"^(\d{8})-(\d{2,})(?!\d)")
BRIDGE_END_MARKER = "[[[BRIDGE_END]]]"
LEGACY_END_MARKER = "<!-- BRIDGE_END -->"

# Line-anchored markers (immune to inline string literals inside Python/JS test code)
_RE_OPEN_TASK = re.compile(r"^[ \t\u00a0]*(?:\[\[\[BRIDGE_TASK([^\]]*)\]\]\]|<bridge-task\b([^>]*)>)[ \t\u00a0]*$", re.IGNORECASE)
_RE_CLOSE_TASK = re.compile(r"^[ \t\u00a0]*(?:\[\[\[/BRIDGE_TASK\]\]\]|</bridge-task>)[ \t\u00a0]*$", re.IGNORECASE)
_RE_OPEN_FILE = re.compile(r"^[ \t\u00a0]*(?:\[\[\[BRIDGE_FILE([^\]]*)\]\]\]|<bridge-file\b([^>]*)>)[ \t\u00a0]*$", re.IGNORECASE)
_RE_CLOSE_FILE = re.compile(r"^[ \t\u00a0]*(?:\[\[\[/BRIDGE_FILE\]\]\]|</bridge-file>)[ \t\u00a0]*$", re.IGNORECASE)
_RE_OPEN_FETCH = re.compile(r"^[ \t\u00a0]*(?:\[\[\[BRIDGE_FETCH([^\]]*)\]\]\]|<bridge-fetch\b([^>]*)>)[ \t\u00a0]*$", re.IGNORECASE)
_RE_CLOSE_FETCH = re.compile(r"^[ \t\u00a0]*(?:\[\[\[/BRIDGE_FETCH\]\]\]|</bridge-fetch>)[ \t\u00a0]*$", re.IGNORECASE)
_RE_OPEN_DONE = re.compile(r"^[ \t\u00a0]*(?:\[\[\[BRIDGE_DONE([^\]]*)\]\]\]|<bridge-done\b([^>]*)>)[ \t\u00a0]*$", re.IGNORECASE)
_RE_CLOSE_DONE = re.compile(r"^[ \t\u00a0]*(?:\[\[\[/BRIDGE_DONE\]\]\]|</bridge-done>)[ \t\u00a0]*$", re.IGNORECASE)
_RE_OPEN_HANDOFF = re.compile(r"^[ \t\u00a0]*(?:\[\[\[BRIDGE_HANDOFF([^\]]*)\]\]\]|<bridge-handoff\b([^>]*)>)[ \t\u00a0]*$", re.IGNORECASE)
_RE_CLOSE_HANDOFF = re.compile(r"^[ \t\u00a0]*(?:\[\[\[/BRIDGE_HANDOFF\]\]\]|</bridge-handoff>)[ \t\u00a0]*$", re.IGNORECASE)
_RE_END_LINE = re.compile(r"^[ \t\u00a0]*(?:\[\[\[BRIDGE_END\]\]\]|<!--\s*BRIDGE_END\s*-->)[ \t\u00a0]*$", re.IGNORECASE)
_RE_FENCE = re.compile(r"^[ \t\u00a0]*(`{3,}|~{3,})")

# High-risk static audit patterns (trigger PAUSED_HUMAN before local execution)
HIGH_RISK_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("git_push", re.compile(r"(?i)(?:\bgit\s+(?:-[^\n]*\s+)?push\b|['\"]git['\"]\s*,\s*[^\]]*['\"]push['\"])")),
    ("git_force_reset", re.compile(r"(?i)\bgit\s+reset\s+--hard\b|\bgit\s+clean\s+-[a-z]*f")),
    (
        "recursive_delete",
        re.compile(
            r"(?i)(?:\brm\s+-[a-z]*r[a-z]*f|\brm\s+-[a-z]*f[a-z]*r|"
            r"\bremove-item\b[^\n]*-recurse|\bdel\s+/[sqf]|\brd\s+/s|\brmdir\s+/s|"
            r"\bshutil\.rmtree\s*\()"
        ),
    ),
    (
        "remote_pipe_exec",
        re.compile(r"(?i)(?:\b(?:curl|wget|irm|iwr|invoke-webrequest)\b[^\n|]*\|\s*(?:sh|bash|zsh|pwsh|powershell|iex|invoke-expression)\b|\binvoke-expression\b|\biex\s*\()"),
    ),
    (
        "sensitive_env_or_key",
        re.compile(
            r"(?i)(?:^|[\s\"'\\/])(?:\.env(?!\.(?:example|sample|template)\b)(?:\.[a-z0-9_-]+)?|id_rsa|id_ed25519|"
            r"credentials\.json|service-account\.json|\.git-credentials)(?:$|[\s\"'\\/:])"
        ),
    ),
    (
        "system_dir_mutation",
        re.compile(r"(?i)(?:C:\\Windows\\|C:\\Program Files|HKLM:|reg\s+delete|format\s+[a-z]:)"),
    ),
    (
        "human_confirmation_text",
        re.compile(r"(?im)(?:requires_human\s*:\s*true|(?<!## 阻塞 / )(?<!无)待拍板(?!项\s*[:：]?\s*(?:无|None))|需人工确认|请用户确认后再执行)"),
    ),
]


def default_config(bus_dir: Path) -> dict[str, Any]:
    return {
        "bus_dir": str(bus_dir),
        "host": DEFAULT_HOST,
        "port": DEFAULT_PORT,
        "token": secrets.token_hex(24),
        "default_executor": "agy",
        "agy_dispatch_mode": "cli",
        "agy_ide_model": "auto",
        "ide_dedicated_window": True,
        "max_ide_window_turns": 6,
        "ide_max_context_tokens": 180000,
        "reuse_local_session": True,
        "max_local_session_turns": 8,
        "agy_bin": "agy",
        "agy_mode": "auto",
        "agy_skip_permissions": False,
        "agy_extra_args": [],
        "dsh_bin": "dsh",
        "dsh_permission_mode": "workspace-write",
        "dsh_approval_policy": "never",
        "dsh_extra_args": [],
        "max_rounds": 5,
        "max_consecutive_failures": 2,
        "max_fetch_per_round": 4,
        "max_continuations": 3,
        "max_job_retries": 2,
        "cooldown_seconds": 6,
        "exec_timeout_seconds": 900,
        "auto_continue_default": True,
        "gem_url": "https://gemini.google.com/app",
        "auto_inject_protocol": True,
        "auto_rollover_enabled": True,
        "windows_toast": False,
        "max_session_turns": 12,
        "max_session_chars": 1200000,
        "mirror_drive_dir": "",
        "fetch_allowed_roots": [
            str(bus_dir),
            str(Path.home() / ".gemini" / "bridge-tools"),
        ],
    }


def ensure_bus_dirs(bus_dir: Path | None = None) -> Path:
    root = (bus_dir or DEFAULT_BUS_DIR).resolve()
    root.mkdir(parents=True, exist_ok=True)
    for rel in SUBDIRS:
        (root / rel).mkdir(parents=True, exist_ok=True)
    return root


def atomic_write_text(path: Path, content: str, encoding: str = "utf-8", retries: int = 5) -> None:
    """Atomically write text via same-directory temp file + replace(), retrying transient Windows PermissionError."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        tmp.write_text(content, encoding=encoding)
        last_exc: Exception | None = None
        for attempt in range(max(1, retries)):
            try:
                tmp.replace(path)
                return
            except PermissionError as exc:
                last_exc = exc
                if attempt + 1 >= retries:
                    break
                time.sleep(0.03 + attempt * 0.015)
        if last_exc is not None:
            raise last_exc
    finally:
        if tmp.exists():
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass


def load_config(bus_dir: Path | None = None) -> dict[str, Any]:
    root = ensure_bus_dirs(bus_dir)
    cfg_path = root / "bridge_config.json"
    defaults = default_config(root)
    if not cfg_path.exists():
        atomic_write_text(cfg_path, json.dumps(defaults, ensure_ascii=False, indent=2), encoding="utf-8")
        return defaults
    try:
        loaded = json.loads(cfg_path.read_text(encoding="utf-8"))
    except Exception:
        loaded = {}
    merged = {**defaults, **loaded}
    merged["bus_dir"] = str(root)
    # Migrate legacy 'ui' (new IDE tab per round) cleanly to 'ide' (in-session IDE loop)
    if str(merged.get("agy_dispatch_mode") or "").strip().lower() == "ui":
        merged["agy_dispatch_mode"] = "ide"
    if "agy_ui_model" in loaded and "agy_ide_model" not in loaded:
        merged["agy_ide_model"] = loaded["agy_ui_model"] or "auto"
    if not merged.get("token"):
        merged["token"] = secrets.token_hex(24)
    if loaded != merged:
        atomic_write_text(cfg_path, json.dumps(merged, ensure_ascii=False, indent=2), encoding="utf-8")
    return merged


def save_config(cfg: dict[str, Any], bus_dir: Path | None = None) -> None:
    root = ensure_bus_dirs(bus_dir or Path(cfg.get("bus_dir", DEFAULT_BUS_DIR)))
    cfg_path = root / "bridge_config.json"
    atomic_write_text(cfg_path, json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def estimate_ide_context_tokens(
    conversation_id: str,
    app_data_dir: Path | None = None,
) -> dict[str, Any]:
    """Estimate net context tokens used in an Antigravity IDE conversation since its latest /compact.
    Reads `<appDataDir>/brain/<conversation_id>/.system_generated/logs/transcript.jsonl`."""
    cid = (conversation_id or "").strip()
    if not cid:
        return {"found": False, "total_bytes": 0, "net_bytes": 0, "est_tokens": 0, "path": ""}
    root = app_data_dir or (Path.home() / ".gemini" / "antigravity")
    tpath = root / "brain" / cid / ".system_generated" / "logs" / "transcript.jsonl"
    if not tpath.is_file():
        return {"found": False, "total_bytes": 0, "net_bytes": 0, "est_tokens": 0, "path": str(tpath)}
    try:
        raw = tpath.read_bytes()
    except OSError:
        return {"found": False, "total_bytes": 0, "net_bytes": 0, "est_tokens": 0, "path": str(tpath)}
    total_bytes = len(raw)
    # Find the latest compaction boundary so prior compacted turns are excluded from net context estimate
    marker_pos = -1
    for marker in (b"<CONTEXT_SUMMARY>", b"CONTEXT_SUMMARY", b'"/compact"'):
        idx = raw.rfind(marker)
        if idx > marker_pos:
            marker_pos = idx
    net_bytes = (total_bytes - marker_pos) if marker_pos >= 0 else total_bytes
    est_tokens = int(net_bytes / 3.5)
    return {
        "found": True,
        "total_bytes": total_bytes,
        "net_bytes": net_bytes,
        "est_tokens": est_tokens,
        "path": str(tpath),
    }


def compute_next_id(bus_dir: Path, date_str: str | None = None) -> str:
    dstr = date_str or datetime.now().strftime("%Y%m%d")
    max_seq = 0
    for sub in ("01-inbox_from_gemini", "02-outbox_from_agy", "99-archive"):
        folder = bus_dir / sub
        if not folder.exists():
            continue
        for entry in folder.iterdir():
            m = TASK_ID_RE.match(entry.name)
            if m and m.group(1) == dstr:
                max_seq = max(max_seq, int(m.group(2)))
    return f"{dstr}-{max_seq + 1:02d}"


def heal_windows_dot_path(raw_path: str) -> str:
    """Repair paths where Markdown ate backslash before a dot dir (e.g. C:\\Users\\alice.gemini -> C:\\Users\\alice\\.gemini)."""
    cleaned = raw_path.strip().strip("\"'`")
    if not cleaned:
        return cleaned
    if Path(cleaned).exists():
        return cleaned
    # Try inserting a backslash before common hidden dot segments like .gemini, .dsh, .config, .agents
    for dot_seg in (".gemini", ".dsh", ".agents", ".config", ".vscode"):
        bad = re.compile(rf"([A-Za-z0-9_-])({re.escape(dot_seg)})(?=[\\/]|$)", re.IGNORECASE)
        cand = bad.sub(r"\1\\\2", cleaned)
        if cand != cleaned and Path(cand).exists():
            return cand
    return cleaned


def _extract_header_scan_lines(text: str) -> list[str]:
    """If text starts with YAML frontmatter ('---' ... '---'), return ONLY the lines inside it;
    otherwise fall back to scanning the top 80 lines."""
    lines = text.lstrip("\ufeff").splitlines()
    first_non_empty = 0
    while first_non_empty < len(lines) and not lines[first_non_empty].strip():
        first_non_empty += 1
    if first_non_empty < len(lines) and lines[first_non_empty].strip() == "---":
        for idx in range(first_non_empty + 1, len(lines)):
            if lines[idx].strip() == "---":
                return lines[first_non_empty + 1 : idx]
    return lines[:80]


def parse_header_list_values(text: str, keys: tuple[str, ...]) -> list[str]:
    """Extract multi-value YAML list items for any matching key without splitting items containing commas."""
    key_set = {k.lower() for k in keys}
    results: list[str] = []
    current_list_key: str | None = None
    for line in _extract_header_scan_lines(text):
        if line.strip() == "---":
            continue
        list_m = re.match(r"^\s+-\s+`?([^`\r\n]+?)`?\s*$", line)
        if list_m and current_list_key in key_set:
            val = list_m.group(1).strip().strip("\"'`")
            if val:
                results.append(val)
            continue
        m = re.match(r"^\s*[-*]?\s*`?([a-zA-Z0-9_]+)`?\s*:\s*(.*)$", line)
        if m:
            key = m.group(1).lower()
            raw_val = m.group(2).strip().strip("`")
            if raw_val == "":
                current_list_key = key
            else:
                current_list_key = None
                if key in key_set:
                    cleaned = raw_val.strip("[]")
                    if key == "path" and "," in cleaned and not cleaned.startswith(("\"", "'")):
                        results.append(cleaned.strip().strip("\"'`"))
                    else:
                        for item in cleaned.split(","):
                            item_c = item.strip().strip("\"'`")
                            if item_c:
                                results.append(item_c)
        else:
            current_list_key = None
    return results


def parse_header_meta(text: str) -> dict[str, str]:
    """Extract key: value pairs and simple YAML list items from YAML frontmatter (or top 80 lines if no frontmatter)."""
    fields: dict[str, str] = {}
    current_list_key: str | None = None
    for line in _extract_header_scan_lines(text):
        if line.strip() == "---":
            continue
        list_m = re.match(r"^\s+-\s+`?([^`\r\n]+?)`?\s*$", line)
        if list_m and current_list_key:
            prev = fields.get(current_list_key, "")
            val = list_m.group(1).strip()
            fields[current_list_key] = f"{prev}, {val}" if prev else val
            continue
        m = re.match(r"^\s*[-*]?\s*`?([a-zA-Z0-9_]+)`?\s*:\s*(.*)$", line)
        if m:
            key = m.group(1).lower()
            raw_val = m.group(2).strip().strip("`")
            if raw_val == "":
                current_list_key = key
                fields.setdefault(key, "")
            else:
                current_list_key = None
                fields[key] = raw_val
        else:
            current_list_key = None
    for pk in ("target_dir", "target_repo", "target", "base_dir"):
        if pk in fields and fields[pk]:
            fields[pk] = heal_windows_dot_path(fields[pk])
    return fields


def _strip_outer_code_fence(content: str) -> str:
    """If content is wrapped in a single markdown code fence, unwrap it cleanly."""
    stripped = content.strip()
    m = re.match(r"^(`{3,}|~{3,})[a-zA-Z0-9_+-]*\r?\n(.*?)\r?\n\1$", stripped, re.DOTALL)
    if m:
        return m.group(2)
    return stripped


def _parse_attrs(attrs_raw: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for am in re.finditer(r'([a-zA-Z0-9_-]+)\s*=\s*"([^"]*)"', attrs_raw or ""):
        out[am.group(1).lower()] = am.group(2).strip()
    return out


def parse_web_reply(raw_text: str) -> dict[str, Any]:
    """Parse structured Gemini Web bridge reply blocks using a line-anchored state machine.

    Respects fenced code blocks inside BRIDGE_FILE / BRIDGE_TASK so test code containing
    string literals like '[[[BRIDGE_FILE name="b.txt"]]]' never prematurely closes a block.
    """
    text = raw_text.replace("\r\n", "\n").replace("\u200b", "").replace("\ufeff", "")
    lines = text.split("\n")

    has_end_marker = False
    open_block: str | None = None  # TASK | FILE | FETCH | DONE | HANDOFF
    open_attrs: dict[str, str] = {}
    buf: list[str] = []
    fence_char: str | None = None
    fence_len = 0

    task_blocks: list[tuple[dict[str, str], str]] = []
    file_blocks: list[dict[str, str]] = []
    fetch_blocks: list[str] = []
    done_blocks: list[str] = []
    handoff_blocks: list[str] = []
    saw_any_protocol = False

    def _update_fence(line: str) -> None:
        nonlocal fence_char, fence_len
        fm = _RE_FENCE.match(line)
        if not fm:
            return
        tok = fm.group(1)
        ch = tok[0]
        ln = len(tok)
        if fence_char is None:
            fence_char = ch
            fence_len = ln
        elif ch == fence_char and ln >= fence_len and line.strip(" \t\u00a0") == ch * ln:
            fence_char = None
            fence_len = 0

    def _unwrap_marker_line(line: str) -> str:
        s = line.strip(" \t\u00a0")
        # Handle Setext heading / Markdown decoration around standalone protocol markers
        # e.g. `## [[[BRIDGE_TASK]]]` when Gemini emits `[[[BRIDGE_TASK]]]\n---`
        s = re.sub(r"^(?:#{1,6}\s+|>\s+)+", "", s).strip(" \t\u00a0")
        if (s.startswith("**") and s.endswith("**")) or (s.startswith("__") and s.endswith("__")):
            s = s[2:-2].strip(" \t\u00a0")
        if s.startswith("`") and s.endswith("`") and s.count("`") == 2:
            s = s[1:-1].strip(" \t\u00a0")
        return s

    for line in lines:
        if open_block is None:
            mline = _unwrap_marker_line(line)
            if _RE_END_LINE.match(mline):
                has_end_marker = True
                continue
            m = _RE_OPEN_TASK.match(mline)
            if m:
                saw_any_protocol = True
                open_block = "TASK"
                open_attrs = _parse_attrs((m.group(1) or "") + " " + (m.group(2) or ""))
                buf = []
                fence_char = None
                fence_len = 0
                continue
            m = _RE_OPEN_FILE.match(mline)
            if m:
                saw_any_protocol = True
                open_block = "FILE"
                open_attrs = _parse_attrs((m.group(1) or "") + " " + (m.group(2) or ""))
                buf = []
                fence_char = None
                fence_len = 0
                continue
            m = _RE_OPEN_FETCH.match(mline)
            if m:
                saw_any_protocol = True
                open_block = "FETCH"
                open_attrs = {}
                buf = []
                fence_char = None
                fence_len = 0
                continue
            m = _RE_OPEN_DONE.match(mline)
            if m:
                saw_any_protocol = True
                open_block = "DONE"
                open_attrs = {}
                buf = []
                fence_char = None
                fence_len = 0
                continue
            m = _RE_OPEN_HANDOFF.match(mline)
            if m:
                saw_any_protocol = True
                open_block = "HANDOFF"
                open_attrs = {}
                buf = []
                fence_char = None
                fence_len = 0
                continue
            continue

        # Inside an open block: only recognize closing marker when NOT inside a fenced code block
        if fence_char is None:
            mline = _unwrap_marker_line(line)
            if open_block == "TASK" and _RE_CLOSE_TASK.match(mline):
                task_blocks.append((open_attrs, _strip_outer_code_fence("\n".join(buf))))
                open_block = None
                continue
            if open_block == "FILE" and _RE_CLOSE_FILE.match(mline):
                fname = Path(open_attrs.get("name") or open_attrs.get("filename") or "").name
                if fname:
                    file_blocks.append({"name": fname, "content": _strip_outer_code_fence("\n".join(buf))})
                open_block = None
                continue
            if open_block == "FETCH" and _RE_CLOSE_FETCH.match(mline):
                fetch_blocks.append(_strip_outer_code_fence("\n".join(buf)))
                open_block = None
                continue
            if open_block == "DONE" and _RE_CLOSE_DONE.match(mline):
                done_blocks.append(_strip_outer_code_fence("\n".join(buf)))
                open_block = None
                continue
            if open_block == "HANDOFF" and _RE_CLOSE_HANDOFF.match(mline):
                handoff_blocks.append(_strip_outer_code_fence("\n".join(buf)))
                open_block = None
                continue

        _update_fence(line)
        buf.append(line)

    # Also accept end marker at end of text even if concatenated on last line
    tail_trimmed = text.rstrip(" \t\r\n\u00a0")
    if not has_end_marker and (tail_trimmed.endswith(BRIDGE_END_MARKER) or tail_trimmed.endswith(LEGACY_END_MARKER)):
        has_end_marker = True

    if saw_any_protocol and (open_block is not None or (not has_end_marker and (task_blocks or file_blocks or handoff_blocks))):
        return {
            "kind": "TRUNCATED",
            "truncated": True,
            "open_block": open_block,
            "has_end_marker": has_end_marker,
        }

    if handoff_blocks and not task_blocks:
        body = handoff_blocks[-1].strip()
        return {
            "kind": "HANDOFF",
            "truncated": False,
            "summary": body,
            "meta": parse_header_meta(body),
        }

    if done_blocks and not task_blocks:
        body = done_blocks[-1].strip()
        return {
            "kind": "DONE",
            "truncated": False,
            "summary": body,
            "meta": parse_header_meta(body),
        }

    if fetch_blocks and not task_blocks:
        body = fetch_blocks[-1].strip()
        meta = parse_header_meta(body)
        paths = parse_header_list_values(body, ("paths", "files", "path"))
        if not paths:
            for ln in body.splitlines():
                if re.match(r"^\s*[-*]?\s*`?[a-zA-Z0-9_]+`?\s*:", ln):
                    continue
                m = re.match(r"^\s*[-*]\s+`?([^`\r\n]+)`?\s*$", ln)
                if m:
                    cleaned = m.group(1).strip().strip("\"'`")
                    if cleaned:
                        paths.append(cleaned)
        return {
            "kind": "FETCH",
            "truncated": False,
            "target_dir": meta.get("target_dir") or meta.get("base_dir") or "",
            "paths": paths,
            "mode": (meta.get("mode") or "attach").lower(),
            "reason": meta.get("reason") or "",
            "raw": body,
        }

    if task_blocks:
        attrs, task_md = task_blocks[-1]
        meta = parse_header_meta(task_md)
        for k, v in attrs.items():
            meta.setdefault(k, v)
        return {
            "kind": "TASK",
            "truncated": False,
            "task_md": task_md,
            "meta": meta,
            "files": file_blocks,
            "has_end_marker": has_end_marker,
        }

    if text.lstrip().startswith("---\n") and re.search(r"(?m)^id\s*:\s*\d{8}-\d{2,}", text[:600]):
        meta = parse_header_meta(text)
        return {
            "kind": "TASK",
            "truncated": False,
            "task_md": text.strip(),
            "meta": meta,
            "files": [],
            "has_end_marker": has_end_marker,
        }

    return {
        "kind": "PLAIN",
        "truncated": False,
        "text": text.strip(),
    }


def _strip_forbidden_section(task_md: str) -> str:
    """Remove `forbidden:` lines and standalone prohibition sentences before scanning for dangerous commands.
    Does NOT exempt lines that contain contrast clauses like '禁止..., 但需要执行 git push'."""
    cleaned_lines: list[str] = []
    in_forbidden = False
    for line in task_md.splitlines():
        stripped = line.strip()
        low = stripped.lower()
        m_forb = re.match(r"^[-*]?\s*`?forbidden`?\s*:(.*)$", low)
        if m_forb:
            rest = m_forb.group(1).strip()
            in_forbidden = not bool(rest)
            if rest and re.search(r"(?:但是|但|不过|除非|\bbut\b|\bexcept\b|;|&&)", line, re.IGNORECASE):
                cleaned_lines.append(line)
            continue
        if in_forbidden:
            if not stripped:
                in_forbidden = False
                cleaned_lines.append(line)
                continue
            if stripped == "---" or stripped.startswith("#"):
                in_forbidden = False
            elif re.match(r"^\s*[-*]\s+", line):
                if not re.search(r"(?:但是|但|不过|除非|\bbut\b|\bexcept\b|;|&&)", line, re.IGNORECASE):
                    continue
            else:
                in_forbidden = False
        # Only skip pure prohibition statements (no contrast conjunctions like 但是/但/不过/except/but)
        if re.search(r"^\s*[-*]?\s*(?:严禁|禁止|不得|切勿|不要|(?:do not|never)\b)", line, re.IGNORECASE):
            if not re.search(r"(?:但是|但|不过|除非|\bbut\b|\bexcept\b|;|&&)", line, re.IGNORECASE):
                continue
        cleaned_lines.append(line)
    return "\n".join(cleaned_lines)


def audit_task_safety(
    task_md: str,
    attachments: list[tuple[str, str]] | None = None,
) -> list[dict[str, str]]:
    """Return a list of high-risk findings; empty list means safe for automated execution."""
    findings: list[dict[str, str]] = []
    meta = parse_header_meta(task_md)

    if meta.get("requires_human", "").lower() in {"true", "1", "yes"}:
        findings.append({
            "rule": "requires_human_flag",
            "source": "task_header",
            "snippet": "requires_human: true",
        })

    sanitized_md = _strip_forbidden_section(task_md)
    for rule_name, pattern in HIGH_RISK_PATTERNS:
        m = pattern.search(sanitized_md)
        if m:
            line = _extract_line_around(sanitized_md, m.start())
            findings.append({
                "rule": rule_name,
                "source": "task.md",
                "snippet": line[:160],
            })

    for fname, content in attachments or []:
        for rule_name, pattern in HIGH_RISK_PATTERNS:
            if rule_name == "human_confirmation_text":
                continue
            m = pattern.search(content)
            if m:
                line = _extract_line_around(content, m.start())
                findings.append({
                    "rule": rule_name,
                    "source": fname,
                    "snippet": line[:160],
                })

    return findings


def _extract_line_around(text: str, pos: int) -> str:
    start = text.rfind("\n", 0, pos) + 1
    end = text.find("\n", pos)
    if end == -1:
        end = len(text)
    return text[start:end].strip()


def mirror_to_drive(src_file: Path, bus_dir: Path, cfg: dict[str, Any]) -> None:
    """Optional non-blocking mirror copy to Google Drive folder if configured & available."""
    mirror_raw = (cfg.get("mirror_drive_dir") or "").strip()
    if not mirror_raw:
        return
    mirror_root = Path(mirror_raw)
    if not mirror_root.exists():
        return
    try:
        rel = src_file.resolve().relative_to(bus_dir.resolve())
        dest = mirror_root / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src_file, dest)
    except Exception:
        pass


def send_windows_toast(
    title: str,
    message: str,
    level: str = "info",
    sound: bool = False,
    enabled: bool = False,
) -> None:
    """Disabled by default (prefer Edge chrome.notifications + AGY wait callback).
    Pass enabled=True or set GEMINI_BRIDGE_ENABLE_TOAST=1 to opt into Windows Toast."""
    opt_in = enabled or os.environ.get("GEMINI_BRIDGE_ENABLE_TOAST") == "1"
    if not opt_in or os.name != "nt" or os.environ.get("GEMINI_BRIDGE_NO_TOAST") == "1":
        return
    import base64
    from xml.sax.saxutils import escape as xml_escape

    clean_title = (title or "Gemini Bridge").replace("\r", " ").replace("\n", " ").strip()[:80]
    clean_msg = (message or "").replace("\r", " ").replace("\n", " ").strip()[:240]
    xml_title = xml_escape(clean_title)
    xml_msg = xml_escape(clean_msg)
    ps_title = clean_title.replace("'", "''")
    ps_msg = clean_msg.replace("'", "''")
    is_alert = level.lower() in {"warn", "warning", "error", "alert"}
    toast_audio = "ms-winsoundevent:Notification.Reminder" if is_alert else "ms-winsoundevent:Notification.Default"
    audio_tag = f'<audio src="{toast_audio}"/>' if sound else '<audio silent="true"/>'

    toast_xml = (
        f'<toast duration="long">'
        f'<visual><binding template="ToastGeneric">'
        f'<text>{xml_title}</text>'
        f'<text>{xml_msg}</text>'
        f'</binding></visual>'
        f'{audio_tag}'
        f'</toast>'
    )
    toast_xml_b64 = base64.b64encode(toast_xml.encode("utf-8")).decode("ascii")

    # Note: WinRT ToastNotificationManager projection requires Windows PowerShell 5.1 (.NET Framework);
    # PowerShell 7 (.NET Core/8+) dropped built-in ContentType=WindowsRuntime support.
    ps_script = f"""
$sent = $false
try {{
    [void][Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime]
    [void][Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime]
    $xmlStr = [System.Text.Encoding]::UTF8.GetString([System.Convert]::FromBase64String('{toast_xml_b64}'))
    $doc = New-Object Windows.Data.Xml.Dom.XmlDocument
    $doc.LoadXml($xmlStr)
    $toast = New-Object Windows.UI.Notifications.ToastNotification $doc
    $appId = '{{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}}\\WindowsPowerShell\\v1.0\\powershell.exe'
    [Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($appId).Show($toast)
    $sent = $true
    Start-Sleep -Milliseconds 600
}} catch {{
    $sent = $false
}}
if (-not $sent) {{
    try {{
        Add-Type -AssemblyName System.Windows.Forms
        Add-Type -AssemblyName System.Drawing
        $n = New-Object System.Windows.Forms.NotifyIcon
        $n.Icon = [System.Drawing.SystemIcons]::{'Warning' if is_alert else 'Information'}
        $n.Visible = $true
        $n.BalloonTipTitle = '{ps_title}'
        $n.BalloonTipText = '{ps_msg}'
        $n.ShowBalloonTip(8000)
        Start-Sleep -Milliseconds 8200
        $n.Visible = $false
        $n.Dispose()
    }} catch {{}}
}}
"""
    encoded = base64.b64encode(ps_script.encode("utf-16le")).decode("ascii")
    try:
        subprocess.Popen(
            ["powershell", "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden", "-EncodedCommand", encoded],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except Exception:
        pass
