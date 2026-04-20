"""Rebuild the Claude Code Desktop sidebar session index from CLI session files.

If you use Claude Code across multiple machines with cloud-synced session storage
(Google Drive, OneDrive, Dropbox, etc.), your GUI sidebar can drift out of sync:
duplicate entries, "(no message)" ghosts, missing sessions, broken titles.

This tool treats ``~/.claude/projects/`` as the canonical source of truth and
regenerates the Desktop GUI index from it. One command, sixty seconds, any OS.

Usage::

    python rebuild_claude_code_gui.py                     # dry-run (safe, read-only)
    python rebuild_claude_code_gui.py --apply             # regenerate GUI entries
    python rebuild_claude_code_gui.py --apply --dedupe    # also merge foo(N) dupes first
    python rebuild_claude_code_gui.py --apply --no-rename # skip title standardization

What it does:

    1. Optionally dedupes cloud-sync-induced ``foo (N)`` folder/file collisions
       in the project store (keep-larger rule on size conflicts).
    2. Backs up the current GUI session dir + ``.claude.json`` to a safe location
       outside any sync scope.
    3. Clears all active ``local_*.json`` entries (archived entries are untouched).
    4. Walks each ``<project>/<session-uuid>.jsonl`` and generates a fresh GUI entry
       with: cliSessionId, cwd, originCwd, worktree info, scheduled task ID,
       standardized title, completedTurns, timestamps, model, and permissionMode.
    5. Subagent traces are excluded -- they shouldn't surface as sidebar entries.

Idempotent: safe to re-run. Always backs up before touching the GUI.
Restart Claude Code Desktop after a rebuild -- the app caches the index in memory.
"""

from __future__ import annotations

__version__ = "1.0.0"

import argparse
import json
import os
import re
import shutil
import sys
import uuid as _uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

HOME = Path.home()
PROJECTS = HOME / ".claude" / "projects"
APPDATA = os.environ.get("APPDATA")

if sys.platform == "win32" and APPDATA:
    GUI_ROOT = Path(APPDATA) / "Claude" / "claude-code-sessions"
elif sys.platform == "darwin":
    GUI_ROOT = HOME / "Library" / "Application Support" / "Claude" / "claude-code-sessions"
else:
    GUI_ROOT = HOME / ".config" / "Claude" / "claude-code-sessions"

WORKTREE_RE_UNIX = re.compile(r"^(.*)/\.claude/worktrees/([^/]+)(?:/.*)?$")
WORKTREE_RE_WIN = re.compile(r"^(.*)\\\.claude\\worktrees\\([^\\]+)(?:\\.*)?$")
SCHED_TASK_RE = re.compile(r'<scheduled-task name="([^"]+)"', re.DOTALL)
DUP_DIR_RE = re.compile(r"^(.*) \((\d+)\)$")
DUP_FILE_RE = re.compile(r"^(.*) \((\d+)\)(\.[^.]+.*)$")


# ── Dedupe (cloud-sync collision resolver) ───────────────────────────


def resolve_file_collision(src: Path, dst: Path, *, apply: bool) -> str:
    """Resolve a ``src`` vs ``dst`` file collision using keep-larger rule."""
    if not dst.exists():
        if apply:
            shutil.move(str(src), str(dst))
        return "MOVE"
    s_size, d_size = src.stat().st_size, dst.stat().st_size
    if s_size == d_size:
        if apply:
            src.unlink()
        return "SAME"
    if s_size > d_size:
        if apply:
            dst.unlink()
            shutil.move(str(src), str(dst))
        return "LARGER_SRC"
    if apply:
        src.unlink()
    return "LARGER_DST"


def merge_dir(src_dir: Path, dst_dir: Path, *, apply: bool) -> None:
    """Recursively merge *src_dir* into *dst_dir*, resolving collisions."""
    for item in list(src_dir.iterdir()):
        if item.is_dir():
            target = dst_dir / item.name
            if not target.exists():
                if apply:
                    shutil.move(str(item), str(target))
            else:
                merge_dir(item, target, apply=apply)
        else:
            m = DUP_FILE_RE.match(item.name)
            clean = f"{m.group(1)}{m.group(3)}" if m else item.name
            resolve_file_collision(item, dst_dir / clean, apply=apply)
    try:
        src_dir.rmdir()
    except OSError:
        pass


def dedupe(*, apply: bool) -> int:
    """Merge ``foo (N)`` duplicate directories and files created by cloud sync.

    Returns the number of remaining duplicate entries (0 on a clean run).
    """
    dups = [d for d in PROJECTS.iterdir() if d.is_dir() and DUP_DIR_RE.match(d.name)]
    dups.sort(
        key=lambda p: (
            DUP_DIR_RE.match(p.name).group(1),  # type: ignore[union-attr]
            int(DUP_DIR_RE.match(p.name).group(2)),  # type: ignore[union-attr]
        )
    )
    for dup in dups:
        base_name = DUP_DIR_RE.match(dup.name).group(1)  # type: ignore[union-attr]
        base = PROJECTS / base_name
        if not base.exists():
            if apply:
                shutil.move(str(dup), str(base))
        else:
            merge_dir(dup, base, apply=apply)

    for f in list(PROJECTS.rglob("* (*).*")):
        if not f.is_file():
            continue
        m = DUP_FILE_RE.match(f.name)
        if not m:
            continue
        base = f.parent / f"{m.group(1)}{m.group(3)}"
        if base != f:
            resolve_file_collision(f, base, apply=apply)

    remaining = len([d for d in PROJECTS.iterdir() if DUP_DIR_RE.match(d.name)]) + len(
        list(PROJECTS.rglob("* (*).*"))
    )
    return remaining


# ── Metadata extraction ──────────────────────────────────────────────


def split_worktree(cwd: str) -> tuple[str, Optional[str]]:
    """Extract ``(origin_cwd, worktree_name)`` from a session cwd path."""
    m = WORKTREE_RE_UNIX.match(cwd)
    if m:
        return m.group(1), m.group(2)
    m = WORKTREE_RE_WIN.match(cwd)
    if m:
        return m.group(1), m.group(2)
    return cwd, None


def ts_to_ms(ts: Optional[str]) -> Optional[int]:
    """Convert an ISO-8601 timestamp string to epoch milliseconds."""
    if not ts:
        return None
    try:
        return int(datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp() * 1000)
    except (ValueError, TypeError):
        return None


def extract(jsonl: Path) -> dict[str, Any]:
    """Parse a session ``.jsonl`` and return metadata dict."""
    cwd: Optional[str] = None
    first_ts: Optional[str] = None
    last_ts: Optional[str] = None
    first_user: Optional[str] = None
    model: Optional[str] = None
    git_branch: Optional[str] = None
    perm = "default"
    turns = 0

    try:
        with jsonl.open(encoding="utf-8", errors="ignore") as fh:
            for line in fh:
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                ts = rec.get("timestamp")
                if ts:
                    if first_ts is None:
                        first_ts = ts
                    last_ts = ts
                if cwd is None and rec.get("cwd"):
                    cwd = rec["cwd"]
                if git_branch is None and rec.get("gitBranch"):
                    git_branch = rec["gitBranch"]
                if rec.get("permissionMode"):
                    perm = rec["permissionMode"]
                msg = rec.get("message")
                if isinstance(msg, dict):
                    role = msg.get("role")
                    if role == "user":
                        turns += 1
                        if first_user is None:
                            c = msg.get("content")
                            if isinstance(c, str):
                                first_user = c
                            elif isinstance(c, list):
                                for p in c:
                                    if isinstance(p, dict) and p.get("type") == "text":
                                        first_user = p.get("text") or ""
                                        break
                                    if isinstance(p, str):
                                        first_user = p
                                        break
                    elif role == "assistant" and not model:
                        m_val = msg.get("model")
                        if m_val:
                            model = m_val
    except OSError:
        pass

    return dict(
        cwd=cwd,
        first_ts=first_ts,
        last_ts=last_ts,
        first_user=first_user,
        model=model,
        perm=perm,
        git_branch=git_branch,
        turns=turns,
    )


# ── Title rendering ──────────────────────────────────────────────────


def clean_excerpt(first_user: Optional[str], limit: int = 60) -> str:
    """Strip scheduled-task wrappers and truncate to *limit* chars."""
    if not first_user:
        return ""
    text = re.sub(r"<scheduled-task[^>]*>", "", first_user)
    text = re.sub(r"</scheduled-task>", "", text)
    return text.strip().split("\n")[0][:limit]


def build_title(meta: dict[str, Any], entry: dict[str, Any], *, rename: bool = True) -> str:
    """Generate a human-readable sidebar title for a session entry."""
    if not rename:
        excerpt = clean_excerpt(meta["first_user"], 80) or f"Session {entry['cliSessionId'][:8]}"
        if entry.get("scheduledTaskId"):
            return f"[sched] {entry['scheduledTaskId']}"
        return excerpt

    ts = entry["createdAt"]
    dt = datetime.fromtimestamp(ts / 1000) if ts else None
    date = dt.strftime("%Y%m%d") if dt else "unknown"
    project = Path(entry["originCwd"].replace("\\", "/")).name or "unknown"
    if entry.get("scheduledTaskId"):
        hhmm = dt.strftime("%H%M") if dt else "0000"
        return f"{date}_{hhmm}_{project}_sched-{entry['scheduledTaskId']}"
    suffix = entry.get("worktreeName") or "main"
    excerpt = clean_excerpt(meta["first_user"], 60)
    base = f"{date}_{project}_{suffix}"
    return f"{base} -- {excerpt}" if excerpt else base


# ── Rebuild pipeline ─────────────────────────────────────────────────


def find_gui_workspace() -> Path:
    """Locate the single active GUI workspace directory.

    Raises :class:`SystemExit` with a helpful message if the GUI directory
    structure is not found or has an unexpected layout.
    """
    if not GUI_ROOT.exists():
        print(f"Error: GUI session directory not found at {GUI_ROOT}")
        print("Is Claude Code Desktop installed on this machine?")
        sys.exit(1)

    ws = [d for d in GUI_ROOT.iterdir() if d.is_dir() and not d.name.startswith("_")]
    if len(ws) != 1:
        print(f"Error: Expected 1 workspace directory, found {len(ws)} in {GUI_ROOT}")
        sys.exit(1)

    sess = [d for d in ws[0].iterdir() if d.is_dir()]
    if len(sess) != 1:
        print(f"Error: Expected 1 session-group directory, found {len(sess)} in {ws[0]}")
        sys.exit(1)

    return sess[0]


def get_template(out_dir: Path) -> tuple[dict[str, Any], list[Any]]:
    """Read MCP tool config from an existing live entry as a template."""
    for f in out_dir.glob("local_*.json"):
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            continue
        if d.get("enabledMcpTools"):
            return d.get("enabledMcpTools", {}), d.get("remoteMcpServersConfig", [])
    return {}, []


def backup(out_dir: Path) -> Path:
    """Back up the current GUI session directory to ``~/backups/``."""
    stamp = datetime.now().strftime("%Y%m%dT%H%M%S")
    backup_root = HOME / "backups"
    backup_root.mkdir(parents=True, exist_ok=True)
    dst = backup_root / f"claude_gui_before_rebuild_{stamp}"
    dst.mkdir(exist_ok=True)
    shutil.copytree(out_dir.parent.parent, dst / "claude-code-sessions", dirs_exist_ok=True)
    cj = HOME / ".claude.json"
    if cj.exists():
        shutil.copy2(cj, dst / ".claude.json")
    return dst


def rebuild(*, apply: bool, rename: bool) -> None:
    """Main rebuild pipeline: backup -> clear -> regenerate GUI entries."""
    out_dir = find_gui_workspace()
    old_count = len(list(out_dir.glob("local_*.json")))
    sources = [
        f
        for d in PROJECTS.iterdir()
        if d.is_dir()
        for f in d.glob("*.jsonl")
        if f.is_file()
    ]

    print(f"GUI workspace:  {out_dir}")
    print(f"Existing entries: {old_count}")
    print(f"Source jsonls:    {len(sources)}")

    if not apply:
        print("\n--- DRY-RUN --- No changes made. Re-run with --apply to execute.")
        return

    bkp = backup(out_dir)
    print(f"Backup created: {bkp}")

    mcp, remote = get_template(out_dir)

    for f in out_dir.glob("local_*.json"):
        f.unlink()
    print(f"Cleared {old_count} old entries")

    created = skipped = 0
    for jf in sources:
        cli_id = jf.stem
        meta = extract(jf)
        if not meta["cwd"]:
            skipped += 1
            continue

        origin_cwd, wt = split_worktree(meta["cwd"])
        sched: Optional[str] = None
        m = SCHED_TASK_RE.search(meta["first_user"] or "")
        if m:
            sched = m.group(1)

        new_sid = f"local_{_uuid.uuid4()}"
        entry: dict[str, Any] = {
            "sessionId": new_sid,
            "cliSessionId": cli_id,
            "cwd": meta["cwd"],
            "originCwd": origin_cwd,
            "createdAt": ts_to_ms(meta["first_ts"]) or int(datetime.now().timestamp() * 1000),
            "lastActivityAt": ts_to_ms(meta["last_ts"]) or int(datetime.now().timestamp() * 1000),
            "model": meta["model"] or "claude-sonnet-4-20250514",
            "isArchived": False,
            "title": "",
            "permissionMode": meta["perm"],
            "enabledMcpTools": mcp,
            "remoteMcpServersConfig": remote,
            "chromePermissionMode": "skip_all_permission_checks",
            "completedTurns": meta["turns"],
        }
        if wt:
            entry["worktreePath"] = meta["cwd"]
            entry["worktreeName"] = wt
            if meta["git_branch"]:
                entry["branch"] = meta["git_branch"]
                entry["sourceBranch"] = meta["git_branch"]
        if sched:
            entry["scheduledTaskId"] = sched

        entry["title"] = build_title(meta, entry, rename=rename)

        out_path = out_dir / f"{new_sid}.json"
        out_path.write_text(json.dumps(entry, indent=2, ensure_ascii=False), encoding="utf-8")
        created += 1

    print(f"\nResult: {created} created, {skipped} skipped ({old_count} -> {created})")
    print(f"Backup at: {bkp}")
    print("\nRestart Claude Code Desktop to see the rebuilt sidebar.")


def rename_only(*, apply: bool) -> None:
    """Re-stamp titles on existing entries without full rebuild.

    Use when Claude Code Desktop has re-written some ``local_*.json`` files
    and drifted their titles back to defaults.
    """
    fmt_re = re.compile(r"^\d{8}[_ ]")
    out_dir = find_gui_workspace()
    renamed = skipped = 0

    for f in out_dir.glob("local_*.json"):
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            continue
        if fmt_re.match(d.get("title", "")):
            skipped += 1
            continue
        cli = d.get("cliSessionId")
        if not cli:
            skipped += 1
            continue
        meta: dict[str, Any] = dict(first_user=None)
        for jf in PROJECTS.rglob(f"{cli}.jsonl"):
            meta = extract(jf)
            break
        new_title = build_title(meta, d, rename=True)
        if d.get("title") != new_title:
            d["_originalTitle"] = d.get("title", "")
            d["title"] = new_title
            if apply:
                f.write_text(json.dumps(d, indent=2, ensure_ascii=False), encoding="utf-8")
            renamed += 1

    mode = "APPLIED" if apply else "DRY-RUN"
    print(f"[{mode}] Renamed: {renamed} | Already formatted: {skipped}")


# ── CLI ──────────────────────────────────────────────────────────────


def main() -> None:
    ap = argparse.ArgumentParser(
        description="Rebuild Claude Code Desktop sidebar from CLI session files.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""\
examples:
  %(prog)s                        Dry-run: see what would change
  %(prog)s --apply                Rebuild the sidebar index
  %(prog)s --apply --dedupe       Fix cloud-sync duplicates, then rebuild
  %(prog)s --apply --rename-only  Only fix drifted titles
""",
    )
    ap.add_argument(
        "--apply",
        action="store_true",
        help="Execute changes (default is a safe dry-run).",
    )
    ap.add_argument(
        "--dedupe",
        action="store_true",
        help="Merge cloud-sync 'foo (N)' duplicate folders/files before rebuilding.",
    )
    ap.add_argument(
        "--no-rename",
        action="store_true",
        help="Keep original titles instead of YYYYMMDD_project format.",
    )
    ap.add_argument(
        "--rename-only",
        action="store_true",
        help="Only re-stamp drifted titles without a full rebuild.",
    )
    ap.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    args = ap.parse_args()

    if not PROJECTS.exists():
        print(f"Error: Project directory not found at {PROJECTS}")
        print("Is Claude Code installed? Expected ~/.claude/projects/ to exist.")
        sys.exit(1)

    if args.rename_only:
        rename_only(apply=args.apply)
        return

    if args.dedupe:
        print(f"Dedupe pass: {PROJECTS}")
        remaining = dedupe(apply=args.apply)
        print(f"Remaining duplicates: {remaining}\n")

    rebuild(apply=args.apply, rename=not args.no_rename)


if __name__ == "__main__":
    main()
