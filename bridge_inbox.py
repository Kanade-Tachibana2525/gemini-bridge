#!/usr/bin/env python3
"""Universal, zero-token maildir helper for AGY/DSH <-> Web Gemini bridge."""

import argparse
import hashlib
import json
import re
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path

from bridge_common import (
    DEFAULT_BUS_DIR,
    audit_task_safety,
    compute_next_id,
    ensure_bus_dirs,
    parse_header_meta,
    parse_web_reply,
    sha256_bytes,
    sha256_file,
)

DEFAULT_BRIDGE = DEFAULT_BUS_DIR
IGNORE_PREFIXES = (".tmp", "~$", "~")
IGNORE_SUFFIXES = (".crdownload", ".part", ".tmp.driveupload")
IGNORE_NAMES = {"desktop.ini", "thumbs.db", ".ds_store"}
TASK_ID_RE = re.compile(r"^(\d{8})-(\d{2,})(?!\d)")


def match_task_prefix(filename: str, task_id: str) -> bool:
    """Match prefix cleanly so 20261202-01 never matches 20261202-010."""
    return bool(re.match(rf"^{re.escape(task_id)}(?!\d)(?:[-._]|$)", filename))


def is_ignored_name(name: str) -> bool:
    low = name.lower()
    return (
        low in IGNORE_NAMES
        or low.startswith(IGNORE_PREFIXES)
        or low.endswith(IGNORE_SUFFIXES)
    )


def check_attachment(inbox: Path, filename: str, expected_sha: str = "") -> dict[str, str]:
    target = inbox / filename
    if not target.is_file():
        return {"file": filename, "status": "missing_wait_sync"}
    actual = sha256_file(target).lower()
    if expected_sha and actual != expected_sha.lower():
        return {"file": filename, "status": "hash_mismatch_wait_sync", "actual_sha256": actual}
    return {"file": filename, "status": "ready", "sha256": actual}


def scan_inbox_tasks(
    bridge: Path,
    default_executor: str = "",
    auto_continue_default: bool | None = None,
    *,
    include_content: bool = False,
) -> tuple[list[dict], list[str]]:
    """Unified inbox scanner used by both CLI (`cmd_scan`) and `bridge_daemon`."""
    inbox = bridge / "01-inbox_from_gemini"
    tasks: list[dict] = []
    if not inbox.exists():
        return tasks, []

    orphan_files: list[str] = []
    md_files: list[Path] = []
    for entry in sorted(inbox.iterdir(), key=lambda p: p.name):
        if not entry.is_file() or is_ignored_name(entry.name):
            continue
        if entry.suffix.lower() == ".md":
            md_files.append(entry)
        else:
            orphan_files.append(entry.name)

    referenced_attachments: set[str] = set()
    for entry in md_files:
        text = entry.read_text(encoding="utf-8", errors="replace")
        meta = parse_header_meta(text)
        id_m = TASK_ID_RE.match(entry.name)
        task_id = meta.get("id") or (id_m.group(0) if id_m else entry.stem)

        att_results = []
        att_name = (
            meta.get("attachment")
            or meta.get("attachments")
            or meta.get("patch")
            or meta.get("patch_file")
            or ""
        )
        att_sha = meta.get("attachment_sha256") or meta.get("patch_sha256") or ""
        att_items = [x.strip(" []") for x in att_name.split(",") if x.strip(" []")]
        for item in att_items:
            referenced_attachments.add(item)
            att_results.append(check_attachment(inbox, item, att_sha if len(att_items) == 1 else ""))

        for other in orphan_files:
            if match_task_prefix(other, task_id) and other not in referenced_attachments:
                referenced_attachments.add(other)
                att_results.append(check_attachment(inbox, other))

        ready = all(a["status"] == "ready" for a in att_results)
        auto_cont_raw = meta.get("auto_continue", "").lower()
        auto_continue = (
            auto_continue_default
            if not auto_cont_raw
            else (auto_cont_raw not in {"false", "0", "no"})
        )
        target_val = meta.get("target_dir") or meta.get("target_repo") or meta.get("target", "")
        task_entry: dict = {
            "file": entry.name,
            "path": str(entry),
            "task_id": task_id,
            "type": meta.get("type", "GENERAL").upper(),
            "executor": (meta.get("executor") or default_executor).lower(),
            "auto_continue": auto_continue,
            "requires_human": meta.get("requires_human", "").lower() in {"true", "1", "yes"},
            "target": target_val,
            "target_dir": target_val,
            "ready": ready,
            "attachments": att_results,
        }
        if include_content:
            task_entry["text"] = text
            task_entry["meta"] = meta
        tasks.append(task_entry)

    unlinked = [f for f in orphan_files if f not in referenced_attachments]
    return tasks, unlinked


def cmd_scan(bridge: Path) -> int:
    outbox = bridge / "02-outbox_from_agy"
    archive = bridge / "99-archive"

    tasks, unlinked = scan_inbox_tasks(bridge)
    archived = sorted(p.name for p in archive.iterdir() if p.is_dir()) if archive.exists() else []
    outbox_items = sorted(p.name for p in outbox.iterdir() if p.is_file() and not is_ignored_name(p.name)) if outbox.exists() else []

    print(json.dumps({
        "inbox_count": len(tasks),
        "tasks": tasks,
        "unlinked_files": unlinked,
        "latest_outbox": outbox_items[-1] if outbox_items else None,
        "latest_archived": archived[-1] if archived else None,
    }, ensure_ascii=False, indent=2))
    return 0


def cmd_next_id(bridge: Path, date_str: str) -> int:
    max_seq = 0
    for sub in ("01-inbox_from_gemini", "02-outbox_from_agy", "99-archive"):
        folder = bridge / sub
        if not folder.exists():
            continue
        for entry in folder.iterdir():
            m = TASK_ID_RE.match(entry.name)
            if m and m.group(1) == date_str:
                max_seq = max(max_seq, int(m.group(2)))
    print(f"{date_str}-{max_seq + 1:02d}")
    return 0


def cmd_backup(bridge: Path, task_id: str, files: list[Path], base_dir: Path | None) -> int:
    backup_root = bridge / "99-archive" / task_id / "backup"
    backup_root.mkdir(parents=True, exist_ok=True)
    backed_up = []
    for f in files:
        src = f.resolve()
        if not src.exists():
            continue
        if base_dir and src.is_relative_to(base_dir.resolve()):
            rel = src.relative_to(base_dir.resolve())
        else:
            rel = Path(src.name)
        dest = backup_root / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        if src.is_file():
            shutil.copy2(src, dest)
            backed_up.append(str(dest))
    print(json.dumps({"backup_root": str(backup_root), "files": backed_up}, ensure_ascii=False))
    return 0


def _check_rel_path(raw_path: str, repo: Path, lineno: int, errors: list[str]) -> None:
    cleaned = raw_path.strip().strip('"')
    if cleaned == "/dev/null" or not cleaned:
        return
    rel = cleaned[2:] if cleaned.startswith(("a/", "b/")) else cleaned
    if Path(rel).is_absolute() or ".." in Path(rel).parts:
        errors.append(f"Line {lineno}: unsafe path traversal '{cleaned}'")
        return
    resolved = (repo / rel).resolve()
    if not resolved.is_relative_to(repo):
        errors.append(f"Line {lineno}: escapes target dir '{rel}'")
    if ".git" in [p.lower() for p in Path(rel).parts] or Path(rel).name.lower().startswith(".env"):
        errors.append(f"Line {lineno}: protected target '{rel}'")


def validate_patch_safety(patch_path: Path, repo: Path) -> list[str]:
    errors: list[str] = []
    text = patch_path.read_text(encoding="utf-8", errors="replace")
    for lineno, line in enumerate(text.splitlines(), start=1):
        if re.match(r"^(new|deleted|old) file mode 120000\b", line):
            errors.append(f"Line {lineno}: symlink mode 120000 is forbidden")
        if line.startswith(("--- ", "+++ ")):
            _check_rel_path(line[4:].split("\t")[0], repo, lineno, errors)
        elif line.startswith(("rename from ", "rename to ", "copy from ", "copy to ")):
            _check_rel_path(line.split(" ", 2)[2], repo, lineno, errors)
    return errors


def cmd_patch(patch_path: Path, repo: Path, apply_changes: bool) -> int:
    if not patch_path.is_file():
        print(f"[ERROR] Patch not found: {patch_path}", file=sys.stderr)
        return 2
    repo = repo.resolve()
    errors = validate_patch_safety(patch_path, repo)
    if errors:
        for err in errors:
            print(f"[SECURITY BLOCK] {err}", file=sys.stderr)
        return 3

    check = subprocess.run(
        ["git", "-C", str(repo), "apply", "--check", str(patch_path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if check.returncode != 0:
        print(f"[CHECK FAILED] {check.stderr.strip()}", file=sys.stderr)
        return check.returncode

    if not apply_changes:
        print("[OK] Patch safety & git apply --check passed.")
        return 0

    res = subprocess.run(
        ["git", "-C", str(repo), "apply", str(patch_path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if res.returncode != 0:
        print(f"[APPLY FAILED] {res.stderr.strip()}", file=sys.stderr)
        return res.returncode

    print("[OK] Patch applied cleanly.")
    return 0


def cmd_archive(bridge: Path, prefix: str) -> int:
    inbox = bridge / "01-inbox_from_gemini"
    dest = bridge / "99-archive" / prefix
    dest.mkdir(parents=True, exist_ok=True)
    moved = []
    if inbox.exists():
        entries = list(inbox.iterdir())
        explicit_attachments: set[str] = set()
        for entry in entries:
            if entry.is_file() and entry.suffix.lower() == ".md" and match_task_prefix(entry.name, prefix):
                text = entry.read_text(encoding="utf-8", errors="replace")
                meta = parse_header_meta(text)
                for key in ("attachment", "attachments", "patch", "patch_file"):
                    raw_att = meta.get(key) or ""
                    for item in raw_att.split(","):
                        cleaned = item.strip(" []\"'`")
                        if cleaned:
                            explicit_attachments.add(Path(cleaned).name)

        for entry in entries:
            if not entry.is_file():
                continue
            if match_task_prefix(entry.name, prefix) or entry.name in explicit_attachments:
                target = dest / entry.name
                if target.exists():
                    stamp = datetime.now().strftime("%H%M%S")
                    target = dest / f"{entry.stem}.{stamp}{entry.suffix}"
                shutil.move(str(entry), str(target))
                moved.append(target.name)
    print(json.dumps({"archived_to": str(dest), "files": moved}, ensure_ascii=False))
    return 0


def _task_id_exists(bridge: Path, task_id: str) -> bool:
    for sub in ("01-inbox_from_gemini", "02-outbox_from_agy", "99-archive"):
        folder = bridge / sub
        if not folder.exists():
            continue
        for entry in folder.iterdir():
            if match_task_prefix(entry.name, task_id):
                return True
    return False


def _rewrite_frontmatter_fields(task_md: str, updates: dict[str, str]) -> str:
    """Update or insert simple scalar keys inside YAML frontmatter safely.

    Also repairs Setext-eaten opening `---` (when Gemini emits `[[[BRIDGE_TASK]]]\\n---`
    and Markdown turns the first `---` into `<h2>`, leaving top-of-file YAML keys bare).
    """
    lines = task_md.splitlines()
    fm: list[str] | None = None
    body_start = 0

    if lines and lines[0].strip() == "---":
        for idx in range(1, min(len(lines), 80)):
            if lines[idx].strip() == "---":
                fm = lines[1:idx]
                body_start = idx + 1
                break
    elif lines and re.match(r"^\s*`?(?:id|slug|type|executor|target_dir|auto_continue|requires_human)`?\s*:", lines[0], re.IGNORECASE):
        # Recover bare YAML header lines until closing `---` or first Markdown heading / prose line
        end_idx = 0
        in_list = False
        for idx in range(0, min(len(lines), 80)):
            ln = lines[idx]
            s = ln.strip()
            if s == "---":
                fm = lines[:idx]
                body_start = idx + 1
                end_idx = -1
                break
            if s.startswith("#"):
                end_idx = idx
                break
            if s == "":
                # Allow blank line inside YAML header if next non-empty line is a list item or YAML key
                nxt = next((lines[j].strip() for j in range(idx + 1, min(len(lines), idx + 4)) if lines[j].strip()), "")
                if nxt.startswith(("-", "*")) or re.match(r"^`?[a-zA-Z0-9_]+`?\s*:", nxt):
                    end_idx = idx + 1
                    continue
                end_idx = idx + 1
                break
            if re.match(r"^\s*`?[a-zA-Z0-9_]+`?\s*:", ln):
                in_list = ln.split(":", 1)[1].strip() == ""
                end_idx = idx + 1
                continue
            if re.match(r"^\s*[-*]\s+", ln) and (in_list or idx > 0):
                end_idx = idx + 1
                continue
            end_idx = idx
            break
        if fm is None and end_idx > 0:
            fm = [x for x in lines[:end_idx] if x.strip() != ""]
            body_start = end_idx

    if fm is not None:
        remaining = dict(updates)
        new_fm: list[str] = []
        for line in fm:
            m = re.match(r"^(\s*`?)([a-zA-Z0-9_]+)(`?\s*:)(.*)$", line)
            if m and m.group(2).lower() in remaining:
                key = m.group(2).lower()
                val = remaining.pop(key)
                if val != "":
                    new_fm.append(f"{key}: {val}")
                continue
            new_fm.append(line)
        for key, val in remaining.items():
            if val != "":
                new_fm.append(f"{key}: {val}")
        body_lines = lines[body_start:]
        while body_lines and body_lines[0].strip() == "":
            body_lines = body_lines[1:]
        return "\n".join(["---", *new_fm, "---", "", *body_lines])

    header_lines = ["---", *[f"{k}: {v}" for k, v in updates.items() if v != ""], "---", ""]
    return "\n".join(header_lines) + task_md


def materialize_web_reply(bridge: Path, raw_text: str) -> dict:
    """Parse a raw Gemini Web reply and write task + attachments to 01-inbox_from_gemini if kind == TASK."""
    ensure_bus_dirs(bridge)
    parsed = parse_web_reply(raw_text)
    if parsed["kind"] != "TASK":
        return parsed

    inbox = bridge / "01-inbox_from_gemini"
    meta = parsed["meta"]
    raw_id = meta.get("id", "")
    # Allocate collision-free task_id BEFORE writing any files so task & attachments never desync
    if TASK_ID_RE.match(raw_id) and not _task_id_exists(bridge, raw_id):
        task_id = raw_id
    else:
        task_id = compute_next_id(bridge)

    slug = re.sub(r"[^a-zA-Z0-9_-]+", "-", meta.get("slug") or meta.get("type") or "task").strip("-").lower()[:40]
    if not slug:
        slug = "task"

    written_files: list[dict[str, str]] = []
    name_remap: dict[str, str] = {}
    used_final_names: set[str] = set()
    for fobj in parsed.get("files", []):
        orig_name = Path(fobj["name"]).name
        # Replace stale YYYYMMDD-NN prefix if task_id was reallocated due to collision
        stripped = re.sub(r"^\d{8}-\d{2,}(?:[-._])", "", orig_name)
        base_final = f"{task_id}-{stripped}" if stripped else f"{task_id}-{orig_name}"
        final_name = base_final
        if final_name in used_final_names or (inbox / final_name).exists():
            p_stem = Path(base_final).stem
            p_suf = Path(base_final).suffix
            seq = 2
            while f"{p_stem}_{seq}{p_suf}" in used_final_names or (inbox / f"{p_stem}_{seq}{p_suf}").exists():
                seq += 1
            final_name = f"{p_stem}_{seq}{p_suf}"
        used_final_names.add(final_name)
        name_remap.setdefault(orig_name, final_name)
        fpath = inbox / final_name
        data = fobj["content"].encode("utf-8")
        fpath.write_bytes(data)
        written_files.append({
            "name": final_name,
            "path": str(fpath),
            "sha256": sha256_bytes(data),
            "bytes": str(len(data)),
        })

    task_md = parsed["task_md"]
    # If file names were normalized to avoid collision, update references in task_md using longest-first boundary regex
    remap_pairs = [(old_n, new_n) for old_n, new_n in name_remap.items() if old_n != new_n]
    if remap_pairs:
        remap_pairs.sort(key=lambda kv: len(kv[0]), reverse=True)
        remap_map = dict(remap_pairs)
        alt = "|".join(re.escape(old_n) for old_n, _ in remap_pairs)
        pat = re.compile(rf"(?<![A-Za-z0-9_.-])(?:{alt})(?![A-Za-z0-9_.-])")
        task_md = pat.sub(lambda m: remap_map[m.group(0)], task_md)

    fm_updates: dict[str, str] = {"id": task_id}
    if written_files:
        fm_updates["attachment"] = ", ".join(w["name"] for w in written_files)
        if len(written_files) == 1:
            fm_updates["attachment_sha256"] = written_files[0]["sha256"]
        else:
            fm_updates["attachment_sha256"] = ""  # Clear single hash when multiple files exist
    task_md = _rewrite_frontmatter_fields(task_md, fm_updates)

    task_file = inbox / f"{task_id}-{slug}.md"
    task_file.write_text(task_md, encoding="utf-8")

    return {
        "kind": "TASK",
        "task_id": task_id,
        "task_file": str(task_file),
        "attachments": written_files,
        "meta": parse_header_meta(task_md),
    }


def cmd_audit(task_path: Path) -> int:
    if not task_path.is_file():
        print(f"[ERROR] Task not found: {task_path}", file=sys.stderr)
        return 2
    task_md = task_path.read_text(encoding="utf-8", errors="replace")
    meta = parse_header_meta(task_md)
    id_m = TASK_ID_RE.match(task_path.name)
    task_id = meta.get("id") or (id_m.group(0) if id_m else task_path.stem)
    attachments: list[tuple[str, str]] = []
    for sibling in sorted(task_path.parent.iterdir()):
        if sibling.is_file() and sibling != task_path and match_task_prefix(sibling.name, task_id):
            attachments.append((sibling.name, sibling.read_text(encoding="utf-8", errors="replace")))
    findings = audit_task_safety(task_md, attachments)
    print(json.dumps({"safe": len(findings) == 0, "task_id": task_id, "findings": findings}, ensure_ascii=False, indent=2))
    return 0 if not findings else 4


def cmd_ingest_reply(bridge: Path, reply_file: Path) -> int:
    if not reply_file.is_file():
        print(f"[ERROR] Reply file not found: {reply_file}", file=sys.stderr)
        return 2
    raw_text = reply_file.read_text(encoding="utf-8", errors="replace")
    result = materialize_web_reply(bridge, raw_text)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Universal bridge maildir helper v2")
    parser.add_argument("--bridge", type=Path, default=DEFAULT_BRIDGE)
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("scan", help="Scan 01-inbox_from_gemini and check attachment integrity")

    p_next = sub.add_parser("next-id", help="Compute non-colliding YYYYMMDD-NN ID across all folders")
    p_next.add_argument("--date", default=datetime.now().strftime("%Y%m%d"))

    p_bak = sub.add_parser("backup", help="Backup target files before overwriting/deleting")
    p_bak.add_argument("task_id")
    p_bak.add_argument("--base", type=Path, default=None)
    p_bak.add_argument("files", nargs="+", type=Path)

    p_check = sub.add_parser("check-patch", help="Optional git patch safety check")
    p_check.add_argument("patch", type=Path)
    p_check.add_argument("--repo", type=Path, required=True)

    p_apply = sub.add_parser("apply-patch", help="Optional git patch safety check + apply")
    p_apply.add_argument("patch", type=Path)
    p_apply.add_argument("--repo", type=Path, required=True)

    p_arch = sub.add_parser("archive", help="Move consumed task files into 99-archive/<task_id>")
    p_arch.add_argument("task_id")

    p_audit = sub.add_parser("audit", help="Static security audit on a task file and its attachments")
    p_audit.add_argument("task_file", type=Path)

    p_ingest = sub.add_parser("ingest-reply", help="Parse raw Gemini Web reply file into 01-inbox_from_gemini")
    p_ingest.add_argument("reply_file", type=Path)

    args = parser.parse_args()
    bridge = ensure_bus_dirs(args.bridge)
    if args.cmd == "scan":
        return cmd_scan(bridge)
    if args.cmd == "next-id":
        return cmd_next_id(bridge, args.date)
    if args.cmd == "backup":
        return cmd_backup(bridge, args.task_id, args.files, args.base)
    if args.cmd == "check-patch":
        return cmd_patch(args.patch.resolve(), args.repo, apply_changes=False)
    if args.cmd == "apply-patch":
        return cmd_patch(args.patch.resolve(), args.repo, apply_changes=True)
    if args.cmd == "archive":
        return cmd_archive(bridge, args.task_id)
    if args.cmd == "audit":
        return cmd_audit(args.task_file.resolve())
    if args.cmd == "ingest-reply":
        return cmd_ingest_reply(bridge, args.reply_file.resolve())
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
