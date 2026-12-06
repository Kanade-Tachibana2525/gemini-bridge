#!/usr/bin/env python3
"""Universal, zero-token, secret-safe workspace snapshot packer for AGY/DSH <-> Web Gemini bridge."""

import argparse
import hashlib
import os
import re
import subprocess
import xml.etree.ElementTree as ET
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any

from bridge_common import DEFAULT_BUS_DIR, ensure_bus_dirs, load_config, mirror_to_drive

DEFAULT_OUT_DIR = DEFAULT_BUS_DIR / "03-context_snapshots"

SKIP_DIRS = {
    ".git",
    "node_modules",
    "venv",
    ".venv",
    ".venv-pdf2",
    "__pycache__",
    "dist",
    "build",
    "target",
    ".next",
    ".nuxt",
    ".cache",
    "backups",
    "Gemini_Work",
}

BINARY_EXTS = {
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".bmp", ".tif", ".tiff",
    ".doc", ".xls", ".ppt", ".pptx",
    ".zip", ".tar", ".gz", ".7z", ".rar", ".apk", ".exe", ".dll", ".so", ".dylib",
    ".db", ".sqlite", ".sqlite3", ".pyc", ".pyd", ".woff", ".woff2", ".mp3", ".mp4", ".wmv",
}

SENSITIVE_NAMES = {
    ".env",
    ".credentials.yaml",
    "credentials.json",
    "service-account.json",
    "bridge_config.json",
    "id_rsa",
    "id_ed25519",
    ".npmrc",
    ".pypirc",
    ".netrc",
    "_netrc",
    ".git-credentials",
    "kubeconfig",
}

SENSITIVE_EXTS = {".pem", ".key", ".p12", ".pfx", ".jks", ".keystore", ".secret", ".ppk", ".ovpn"}

SECRET_PATTERNS = [
    (re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"), "[REDACTED_PRIVATE_KEY]"),
    (re.compile(r"AIza[0-9A-Za-z\-_]{35}"), "[REDACTED_SECRET]"),
    (re.compile(r"sk-[0-9A-Za-z\-_]{20,}"), "[REDACTED_SECRET]"),
    (re.compile(r"gh[pousr]_[0-9A-Za-z]{36,}"), "[REDACTED_SECRET]"),
    (re.compile(r"github_pat_[0-9A-Za-z_]{20,}"), "[REDACTED_SECRET]"),
    (re.compile(r"xox[baprs]-[0-9A-Za-z\-]{10,}"), "[REDACTED_SECRET]"),
    (re.compile(r"AKIA[0-9A-Z]{16}"), "[REDACTED_SECRET]"),
    (re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9\-._~+/]+=*"), r"\1 [REDACTED_SECRET]"),
    (re.compile(r"://([^/\s:@]+):([^/\s@]{3,})@"), r"://\1:[REDACTED_SECRET]@"),
    (
        re.compile(r"""(?im)(['"]?\b(?:password|passwd|secret|api_key|apikey|access_token|private_key|auth_token|bridge_token)\b['"]?\s*[:=]\s*['"])[^'"]{4,}(['"])"""),
        r"\1[REDACTED_SECRET]\2",
    ),
    (
        re.compile(r"""(?im)(['"]token['"]\s*:\s*['"])(?!\[REDACTED)[^'"]{6,}(['"])"""),
        r"\1[REDACTED_SECRET]\2",
    ),
    (
        re.compile(r"""(?im)^(\s*['"]?token['"]?\s*:\s*['"])(?!\[REDACTED)[^'"]{6,}(['"])"""),
        r"\1[REDACTED_SECRET]\2",
    ),
    (
        re.compile(r"""(?im)^(\s*['"]?(?:password|passwd|secret|api_key|apikey|access_token|private_key|auth_token|bridge_token|token)['"]?\s*[:=]\s*)(?!['"\[\{]|\[REDACTED)([^\s#'",]{6,})"""),
        r"\1[REDACTED_SECRET]",
    ),
]


def run_git(repo: Path, args: list[str]) -> str | None:
    try:
        res = subprocess.run(
            ["git", "-C", str(repo), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=True,
        )
        return res.stdout.strip()
    except Exception:
        return None


def is_sensitive_file(path: Path) -> bool:
    name = path.name.lower()
    return (
        name in SENSITIVE_NAMES
        or name.startswith(".env.")
        or path.suffix.lower() in SENSITIVE_EXTS
        or "secret" in name
        or "credential" in name
        or ("token" in name and path.suffix.lower() in {".json", ".yaml", ".yml", ".txt"})
    )


def redact_secrets(text: str) -> str:
    for pat, repl in SECRET_PATTERNS:
        text = pat.sub(repl, text)
    return text


def is_binary_text_check(path: Path) -> bool:
    try:
        chunk = path.read_bytes()[:2048]
        return b"\x00" in chunk
    except OSError:
        return True


def preview_docx(path: Path, max_paras: int = 35) -> str:
    """Extract readable paragraph text preview from .docx using streaming stdlib XML."""
    try:
        with zipfile.ZipFile(path) as zf:
            if "word/document.xml" not in zf.namelist():
                return "[DOCX: missing word/document.xml]"
            paras: list[str] = []
            with zf.open("word/document.xml") as f:
                for _, elem in ET.iterparse(f, events=("end",)):
                    if elem.tag.endswith("}p"):
                        texts = [el.text for el in elem.iter() if el.tag.endswith("}t") and el.text]
                        line = "".join(texts).strip()
                        if line:
                            paras.append(line)
                        elem.clear()
                        if len(paras) >= max_paras:
                            paras.append("... [TRUNCATED DOCX PREVIEW]")
                            break
            return redact_secrets("\n".join(paras)) if paras else "[DOCX: empty text]"
    except Exception as exc:
        return f"[DOCX preview failed: {exc}]"


def _col_ref_to_index(ref: str) -> int | None:
    m = re.match(r"^([A-Za-z]+)", ref)
    if not m:
        return None
    idx = 0
    for ch in m.group(1).upper():
        idx = idx * 26 + (ord(ch) - ord("A") + 1)
    return idx - 1


def preview_xlsx(path: Path, max_sheets: int = 5, max_rows: int = 15) -> str:
    """Extract sheet names and first N rows from .xlsx using streaming iterparse."""
    try:
        with zipfile.ZipFile(path) as zf:
            names = set(zf.namelist())
            shared_strings: list[str] = []
            if "xl/sharedStrings.xml" in names:
                with zf.open("xl/sharedStrings.xml") as sf:
                    for _, elem in ET.iterparse(sf, events=("end",)):
                        if elem.tag.endswith("}si"):
                            parts = [el.text for el in elem.iter() if el.tag.endswith("}t") and el.text]
                            shared_strings.append("".join(parts))
                            elem.clear()

            sheet_titles: list[str] = []
            if "xl/workbook.xml" in names:
                wb_root = ET.fromstring(zf.read("xl/workbook.xml"))
                for sh in wb_root.iter():
                    if sh.tag.endswith("}sheet") and sh.attrib.get("name"):
                        sheet_titles.append(sh.attrib["name"])

            def _sheet_num(name: str) -> int:
                m = re.match(r"^xl/worksheets/sheet(\d+)\.xml$", name)
                return int(m.group(1)) if m else 0

            sheet_files = sorted(
                (n for n in names if re.match(r"^xl/worksheets/sheet\d+\.xml$", n)),
                key=_sheet_num,
            )[:max_sheets]

            out_parts: list[str] = []
            if sheet_titles:
                out_parts.append("Sheets: " + ", ".join(sheet_titles))

            for idx, sfile in enumerate(sheet_files, start=1):
                title = sheet_titles[idx - 1] if idx - 1 < len(sheet_titles) else sfile
                rows_preview: list[str] = []
                with zf.open(sfile) as shf:
                    for _, elem in ET.iterparse(shf, events=("end",)):
                        if not elem.tag.endswith("}row"):
                            continue
                        row_cells: dict[int, str] = {}
                        fallback_col = 0
                        for c in elem:
                            if not c.tag.endswith("}c"):
                                continue
                            col_idx = _col_ref_to_index(c.attrib.get("r", ""))
                            if col_idx is None:
                                col_idx = fallback_col
                            fallback_col = col_idx + 1

                            ctype = c.attrib.get("t", "")
                            val = ""
                            if ctype == "inlineStr":
                                val = "".join(
                                    el.text for el in c.iter() if el.tag.endswith("}t") and el.text
                                )
                            else:
                                v_el = next((el for el in c if el.tag.endswith("}v")), None)
                                if v_el is not None and v_el.text is not None:
                                    if ctype == "s" and v_el.text.isdigit():
                                        si_idx = int(v_el.text)
                                        val = shared_strings[si_idx] if si_idx < len(shared_strings) else v_el.text
                                    elif ctype == "b":
                                        val = "TRUE" if v_el.text == "1" else "FALSE"
                                    else:
                                        val = v_el.text
                            row_cells[col_idx] = val.replace("\n", " ").strip()
                        elem.clear()

                        if any(row_cells.values()):
                            max_col = min(max(row_cells.keys()), 30)
                            ordered = [row_cells.get(ci, "") for ci in range(max_col + 1)]
                            rows_preview.append(" | ".join(ordered))
                        if len(rows_preview) >= max_rows:
                            rows_preview.append("... [TRUNCATED ROWS]")
                            break
                out_parts.append(f"--- Sheet: {title} ---\n" + "\n".join(rows_preview))
            return redact_secrets("\n".join(out_parts)) if out_parts else "[XLSX: empty]"
    except Exception as exc:
        return f"[XLSX preview failed: {exc}]"


def sample_large_text(path: Path, head_lines: int = 25, tail_lines: int = 5) -> tuple[str, int]:
    """Read head + tail lines of oversized text/CSV/log files without blowing context budget."""
    head: list[str] = []
    tail: list[str] = []
    total_lines = 0
    with path.open("r", encoding="utf-8", errors="replace") as f:
        for line in f:
            total_lines += 1
            clean = line.rstrip("\r\n")
            if len(head) < head_lines:
                head.append(clean)
            else:
                tail.append(clean)
                if len(tail) > tail_lines:
                    tail.pop(0)
    parts = [f"[SAMPLED LARGE TEXT: {total_lines} total lines, {path.stat().st_size} bytes]"]
    parts.extend(head)
    if total_lines > head_lines + tail_lines:
        parts.append(f"... [{total_lines - head_lines - len(tail)} lines omitted] ...")
    parts.extend(tail)
    return redact_secrets("\n".join(parts)), total_lines


def collect_files(target: Path, includes: list[str]) -> list[Path]:
    target_root = target.resolve()
    if target_root.is_file():
        return [target_root]

    if includes:
        results: list[Path] = []
        for item in includes:
            sub = (target_root / item).resolve()
            if not sub.is_relative_to(target_root):
                continue
            if sub.is_file() and "Gemini_Work" not in sub.parts:
                results.append(sub)
            elif sub.is_dir():
                for root, dirs, filenames in os.walk(sub):
                    dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS and not d.startswith("."))
                    for name in sorted(filenames):
                        cand = (Path(root) / name).resolve()
                        if cand.is_file() and cand.is_relative_to(target_root):
                            results.append(cand)
        return sorted(set(results))

    tracked = run_git(target_root, ["ls-files", "-co", "--exclude-standard"])
    if tracked is not None:
        results = []
        for line in tracked.splitlines():
            if not line.strip():
                continue
            raw_cand = target_root / line
            if "Gemini_Work" in raw_cand.parts:
                continue
            try:
                resolved = raw_cand.resolve()
            except OSError:
                continue
            if resolved.is_file() and resolved.is_relative_to(target_root):
                results.append(resolved)
        return sorted(set(results))

    collected: list[Path] = []
    for root, dirs, filenames in os.walk(target_root):
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS and not d.startswith("."))
        for name in sorted(filenames):
            try:
                cand = (Path(root) / name).resolve()
            except OSError:
                continue
            if cand.is_file() and cand.is_relative_to(target_root):
                collected.append(cand)
    return collected


def snapshot_content_sha256(snap_path: Path) -> str:
    """Compute SHA-256 of snapshot contents ignoring volatile '- Generated:' timestamp lines."""
    text = snap_path.read_text(encoding="utf-8", errors="replace")
    normalized = "\n".join(
        line for line in text.replace("\r\n", "\n").splitlines()
        if not line.startswith("- Generated:")
    )
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def pack(
    target: Path,
    out_file: Path,
    includes: list[str],
    max_file_kb: int,
    max_total_kb: int,
    max_files: int,
) -> dict[str, Any]:
    base_dir = target.parent if target.is_file() else target
    files = collect_files(target, includes)
    max_file_bytes = max_file_kb * 1024
    max_total_bytes = max_total_kb * 1024

    git_head = run_git(base_dir, ["rev-parse", "--short", "HEAD"]) or "N/A (non-git)"
    git_status = run_git(base_dir, ["status", "-s"]) or "(clean or non-git)"
    git_diff = redact_secrets(run_git(base_dir, ["diff"]) or "")

    tree_lines: list[str] = []
    body_blocks: list[str] = []
    included_count = 0
    total_chars = 0
    max_manifest_lines = 500
    omitted_manifest = 0

    for f in files:
        try:
            rel = f.relative_to(base_dir).as_posix()
        except ValueError:
            continue

        def add_manifest(line: str) -> None:
            nonlocal omitted_manifest
            if len(tree_lines) < max_manifest_lines:
                tree_lines.append(line)
            else:
                omitted_manifest += 1

        if is_sensitive_file(f):
            add_manifest(f"- {rel} [SKIPPED: sensitive]")
            continue

        ext = f.suffix.lower()
        try:
            size = f.stat().st_size
        except OSError:
            continue

        if included_count >= max_files or total_chars > max_total_bytes:
            add_manifest(f"- {rel} [SKIPPED: total budget reached]")
            continue

        if ext == ".pdf":
            add_manifest(f"- {rel} ({size // 1024}KB) [PDF: upload directly to Web Gemini if full read needed]")
            continue

        if ext == ".docx":
            preview = preview_docx(f)
            included_count += 1
            total_chars += len(preview)
            add_manifest(f"- {rel} ({size}B) [DOCX preview]")
            body_blocks.append(f'<file path="{rel}" mode="docx-preview">\n{preview}\n</file>')
            continue

        if ext == ".xlsx":
            preview = preview_xlsx(f)
            included_count += 1
            total_chars += len(preview)
            add_manifest(f"- {rel} ({size}B) [XLSX preview]")
            body_blocks.append(f'<file path="{rel}" mode="xlsx-preview">\n{preview}\n</file>')
            continue

        if ext in BINARY_EXTS or is_binary_text_check(f):
            add_manifest(f"- {rel} [SKIPPED: binary {size // 1024}KB]")
            continue

        if size > max_file_bytes:
            sampled, total_lines = sample_large_text(f)
            included_count += 1
            total_chars += len(sampled)
            add_manifest(f"- {rel} ({size // 1024}KB, {total_lines} lines) [HEAD/TAIL SAMPLED]")
            body_blocks.append(f'<file path="{rel}" mode="head-tail-sample">\n{sampled}\n</file>')
            continue

        safe_text = redact_secrets(f.read_text(encoding="utf-8", errors="replace"))
        included_count += 1
        total_chars += len(safe_text)
        add_manifest(f"- {rel} ({size}B)")
        body_blocks.append(f'<file path="{rel}">\n{safe_text}\n</file>')

    if omitted_manifest:
        tree_lines.append(f"... and {omitted_manifest} more files omitted from manifest ...")

    header = [
        f"# Workspace Context Snapshot: {target.name or str(target)}",
        f"- Generated: {datetime.now().isoformat(timespec='seconds')}",
        f"- Source Path: `{target}`",
        f"- Git HEAD: `{git_head}`",
        f"- Files Included: {included_count} / {len(files)}",
        f"- Est. Tokens: ~{total_chars // 3}",
        "",
        "## Git Status",
        "```text",
        git_status,
        "```",
        "",
        "## File Manifest",
        "```text",
        *tree_lines,
        "```",
    ]

    if git_diff:
        header.extend([
            "",
            "## Uncommitted Diff (Redacted)",
            "```diff",
            git_diff[:60000],
            "```",
        ])

    out_file.parent.mkdir(parents=True, exist_ok=True)
    out_file.write_text("\n".join(header) + "\n\n" + "\n\n".join(body_blocks), encoding="utf-8")
    print(f"[OK] Packed {included_count}/{len(files)} files (~{total_chars // 3} tokens) -> {out_file}")
    return {
        "out_file": str(out_file),
        "included_count": included_count,
        "total_files": len(files),
        "est_tokens": total_chars // 3,
    }


def _enqueue_after_pack(
    bus_dir: Path,
    snapshot_path: Path,
    message: str,
    extra_attachments: list[Path],
    executor: str,
    target_dir: str = "",
) -> None:
    """Enqueue snapshot + optional raw data files to local bridge daemon (or pending queue)."""
    import json
    import urllib.request
    from bridge_common import compute_next_id

    cfg = load_config(bus_dir)
    attachments = [str(snapshot_path.resolve())]
    for att in extra_attachments:
        p = att.resolve()
        if p.is_file() and str(p) not in attachments:
            attachments.append(str(p))

    prompt = message.strip() or (
        f"[BRIDGE AUTO] 已上传最新工作区快照 `{snapshot_path.name}`"
        + (f" 及 {len(attachments) - 1} 个附加数据文件" if len(attachments) > 1 else "")
        + "。请按 agy-bridge v2.2 规划先行协议分析问题并输出精炼 `[[[BRIDGE_TASK]]]`（`type: PLAN`，只汇报问题清单、涉及文件与逐文件修改方案及验收命令，不要输出整文件源码或 apply.py 脚本；如需更多本机文件输出 `[[[BRIDGE_FETCH]]]`；已完成输出 `[[[BRIDGE_DONE]]]`），末尾独占一行附 `[[[BRIDGE_END]]]`。"
    )
    payload = {
        "source": "pack_context",
        "prompt": prompt,
        "attachments": attachments,
        "executor": executor or cfg.get("default_executor", "agy"),
        "target_dir": target_dir,
        "reset_round": True,
    }
    url = f"http://{cfg['host']}:{cfg['port']}/api/ctl/enqueue"
    req = urllib.request.Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "X-Bridge-Token": cfg["token"],
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            body = resp.read().decode("utf-8", errors="replace")
            print(f"[AUTO-SEND] Enqueued to bridge daemon -> {body}")
    except Exception as exc:
        # Fallback: write directly into 04-web_queue/pending so daemon picks it up once started
        job_id = f"{compute_next_id(bus_dir)}-{datetime.now().strftime('%H%M%S')}"
        pending_file = bus_dir / "04-web_queue" / "pending" / f"{job_id}.json"
        pending_file.parent.mkdir(parents=True, exist_ok=True)
        payload["job_id"] = job_id
        payload["created_at"] = datetime.now().isoformat(timespec="seconds")
        pending_file.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"[AUTO-SEND] Daemon offline ({exc}); queued to {pending_file}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Universal zero-token snapshot packer for AGY/DSH bridge v2")
    parser.add_argument("--bus", type=Path, default=DEFAULT_BUS_DIR, help="Bridge bus root directory")
    parser.add_argument("--target", "--repo", dest="target", type=Path, default=Path.cwd(), help="Folder or file to pack")
    parser.add_argument("--name", type=str, default="", help="Snapshot name prefix (defaults to target name)")
    parser.add_argument("--include", nargs="*", default=[], help="Optional relative files/subdirs to include")
    parser.add_argument("--out", type=Path, default=None, help="Explicit output .md path")
    parser.add_argument("--max-file-kb", type=int, default=120, help="Threshold above which text files switch to head/tail sampling")
    parser.add_argument("--max-total-kb", type=int, default=1500, help="Max total payload budget in KB")
    parser.add_argument("--max-files", type=int, default=200, help="Max files to include")
    parser.add_argument("--auto-send", action="store_true", help="Automatically enqueue packed snapshot to Web Gemini via bridge daemon")
    parser.add_argument("--message", "-m", type=str, default="", help="Prompt/instruction sent alongside the snapshot when --auto-send is set")
    parser.add_argument("--attach", nargs="*", type=Path, default=[], help="Extra raw files (.csv/.xlsx/.pdf/.png) to attach with --auto-send")
    parser.add_argument("--executor", choices=["agy", "dsh"], default="", help="Preferred local executor for the resulting task")
    args = parser.parse_args()

    bus_dir = ensure_bus_dirs(args.bus)
    cfg = load_config(bus_dir)
    target = args.target.resolve()
    base_label = args.name.strip() or (target.stem if target.is_file() else target.name) or "workspace"
    snap_name = f"{base_label}_snapshot.md"
    out_file = args.out.resolve() if args.out else (bus_dir / "03-context_snapshots" / snap_name)
    pack(target, out_file, args.include, args.max_file_kb, args.max_total_kb, args.max_files)
    mirror_to_drive(out_file, bus_dir, cfg)
    if args.auto_send:
        target_dir_str = str(target.parent if target.is_file() else target)
        _enqueue_after_pack(bus_dir, out_file, args.message, args.attach, args.executor, target_dir=target_dir_str)


if __name__ == "__main__":
    main()
