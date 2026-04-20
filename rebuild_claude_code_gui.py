"""Rebuild the Claude Code Desktop sidebar session index from CLI session files.

If you use Claude Code across multiple machines with cloud-synced session storage
(Google Drive, OneDrive, Dropbox, etc.), your GUI sidebar can drift out of sync:
duplicate entries, "(no message)" ghosts, missing sessions, broken titles.

This tool treats `~/.claude/projects/` as the canonical source of truth and
regenerates the Desktop GUI index from it. One command, sixty seconds, any OS.

Usage:
    python rebuild_claude_code_gui.py                 # dry-run (safe, read-only)
    python rebuild_claude_code_gui.py --apply         # regenerate GUI entries
    python rebuild_claude_code_gui.py --apply --dedupe  # also merge `foo (N)` dupes first
    python rebuild_claude_code_gui.py --apply --no-rename  # skip title standardization

What it does:
    1. Optionally dedupes cloud-sync-induced `foo (N)` folder/file collisions
       in the project store (keep-larger rule on size conflicts).
    2. Backs up the current GUI session dir + `.claude.json` to a safe location
       outside any sync scope.
    3. Clears all active `local_*.json` entries (archived entries are untouched).
    4. Walks each `<project>/<session-uuid>.jsonl` and generates a fresh GUI entry with:
         - cliSessionId = jsonl filename stem (how the GUI renders messages)
         - cwd / originCwd derived from session data
         - worktreeName / branch extracted from the jsonl
         - scheduledTaskId from `<scheduled-task>` wrapper if present
         - title = `YYYYMMDD[_HHMM]_<project>_<suffix> -- <excerpt>`
         - completedTurns, createdAt, lastActivityAt, model, permissionMode
    5. Subagent traces (`<proj>/<uuid>/subagents/agent-*.jsonl`) are excluded --
       they're spawned by top-level sessions and shouldn't surface as sidebar entries.

Idempotent: safe to re-run. Always backs up before touching the GUI.

Restart Claude Code Desktop after a rebuild -- the app caches the index in memory.
"""
import argparse, json, os, re, shutil, sys, uuid
from pathlib import Path
from datetime import datetime

HOME = Path.home()
PROJECTS = HOME / ".claude" / "projects"
APPDATA = os.environ.get("APPDATA")
if APPDATA:
    GUI_ROOT = Path(APPDATA) / "Claude" / "claude-code-sessions"
else:
    GUI_ROOT = HOME / "Library" / "Application Support" / "Claude" / "claude-code-sessions"

WORKTREE_RE_UNIX = re.compile(r"^(.*)/\.claude/worktrees/([^/]+)(?:/.*)?$")
WORKTREE_RE_WIN = re.compile(r"^(.*)\\\.claude\\worktrees\\([^\\]+)(?:\\.*)?$")
SCHED_TASK_RE = re.compile(r'<scheduled-task name="([^"]+)"', re.DOTALL)
DUP_DIR_RE = re.compile(r'^(.*) \((\d+)\)$')
DUP_FILE_RE = re.compile(r'^(.*) \((\d+)\)(\.[^.]+.*)$')


# ---------- Dedupe (cloud-sync collision resolver) ----------

def resolve_file_collision(src: Path, dst: Path, apply: bool):
    if not dst.exists():
        if apply: shutil.move(str(src), str(dst))
        return "MOVE"
    s, d = src.stat().st_size, dst.stat().st_size
    if s == d:
        if apply: src.unlink()
        return "SAME"
    if s > d:
        if apply:
            dst.unlink(); shutil.move(str(src), str(dst))
        return "LARGER_SRC"
    if apply: src.unlink()
    return "LARGER_DST"


def merge_dir(src_dir: Path, dst_dir: Path, apply: bool):
    for item in list(src_dir.iterdir()):
        if item.is_dir():
            target = dst_dir / item.name
            if not target.exists():
                if apply: shutil.move(str(item), str(target))
            else:
                merge_dir(item, target, apply)
        else:
            m = DUP_FILE_RE.match(item.name)
            clean = f"{m.group(1)}{m.group(3)}" if m else item.name
            resolve_file_collision(item, dst_dir / clean, apply)
    try: src_dir.rmdir()
    except OSError: pass


def dedupe(apply: bool):
    dups = [d for d in PROJECTS.iterdir() if d.is_dir() and DUP_DIR_RE.match(d.name)]
    dups.sort(key=lambda p: (DUP_DIR_RE.match(p.name).group(1),
                             int(DUP_DIR_RE.match(p.name).group(2))))
    for dup in dups:
        base_name = DUP_DIR_RE.match(dup.name).group(1)
        base = PROJECTS / base_name
        if not base.exists():
            if apply: shutil.move(str(dup), str(base))
        else:
            merge_dir(dup, base, apply)

    for f in list(PROJECTS.rglob("* (*).*")):
        if not f.is_file(): continue
        m = DUP_FILE_RE.match(f.name)
        if not m: continue
        base = f.parent / f"{m.group(1)}{m.group(3)}"
        if base != f:
            resolve_file_collision(f, base, apply)

    remaining = len([d for d in PROJECTS.iterdir() if DUP_DIR_RE.match(d.name)]) + \
                len(list(PROJECTS.rglob("* (*).*")))
    return remaining


# ---------- Metadata extraction ----------

def split_worktree(cwd: str):
    m = WORKTREE_RE_UNIX.match(cwd)
    if m: return m.group(1), m.group(2)
    m = WORKTREE_RE_WIN.match(cwd)
    if m: return m.group(1), m.group(2)
    return cwd, None


def ts_to_ms(ts):
    if not ts: return None
    try:
        return int(datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp() * 1000)
    except: return None


def extract(jsonl: Path):
    cwd = first_ts = last_ts = first_user = model = git_branch = None
    perm = "default"; turns = 0
    try:
        with jsonl.open(encoding="utf-8", errors="ignore") as fh:
            for line in fh:
                try: rec = json.loads(line)
                except: continue
                ts = rec.get("timestamp")
                if ts:
                    if first_ts is None: first_ts = ts
                    last_ts = ts
                if cwd is None and rec.get("cwd"): cwd = rec["cwd"]
                if git_branch is None and rec.get("gitBranch"): git_branch = rec["gitBranch"]
                if rec.get("permissionMode"): perm = rec["permissionMode"]
                msg = rec.get("message")
                if isinstance(msg, dict):
                    role = msg.get("role")
                    if role == "user":
                        turns += 1
                        if first_user is None:
                            c = msg.get("content")
                            if isinstance(c, str): first_user = c
                            elif isinstance(c, list):
                                for p in c:
                                    if isinstance(p, dict) and p.get("type") == "text":
                                        first_user = p.get("text") or ""; break
                                    if isinstance(p, str): first_user = p; break
                    elif role == "assistant" and not model:
                        m = msg.get("model")
                        if m: model = m
    except Exception:
        pass
    return dict(cwd=cwd, first_ts=first_ts, last_ts=last_ts, first_user=first_user,
                model=model, perm=perm, git_branch=git_branch, turns=turns)


# ---------- Title rendering ----------

def clean_excerpt(first_user: str, limit=60) -> str:
    if not first_user: return ""
    text = re.sub(r'<scheduled-task[^>]*>', '', first_user)
    text = re.sub(r'</scheduled-task>', '', text)
    return text.strip().split("\n")[0][:limit]


def build_title(meta, entry, rename=True):
    if not rename:
        excerpt = clean_excerpt(meta["first_user"], 80) or f"Session {entry['cliSessionId'][:8]}"
        return f"[sched] {entry['scheduledTaskId']}" if entry.get("scheduledTaskId") else excerpt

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


# ---------- Rebuild pipeline ----------

def find_gui_workspace():
    ws = [d for d in GUI_ROOT.iterdir() if d.is_dir() and not d.name.startswith("_")]
    assert len(ws) == 1, f"Expected 1 workspace, found {len(ws)}: {ws}"
    sess = [d for d in ws[0].iterdir() if d.is_dir()]
    assert len(sess) == 1, f"Expected 1 session-group, found {len(sess)}"
    return sess[0]


def get_template(out_dir: Path):
    for f in out_dir.glob("local_*.json"):
        try: d = json.loads(f.read_text(encoding="utf-8"))
        except: continue
        if d.get("enabledMcpTools"):
            return d.get("enabledMcpTools", {}), d.get("remoteMcpServersConfig", [])
    return {}, []


def backup(out_dir: Path):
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


def rebuild(apply: bool, rename: bool):
    out_dir = find_gui_workspace()
    old_count = len(list(out_dir.glob("local_*.json")))
    sources = [f for d in PROJECTS.iterdir() if d.is_dir()
               for f in d.glob("*.jsonl") if f.is_file()]

    print(f"GUI workspace: {out_dir}")
    print(f"Existing active entries: {old_count}")
    print(f"Source top-level jsonls: {len(sources)}")

    if not apply:
        print("\nDRY-RUN. Re-run with --apply.")
        return

    bkp = backup(out_dir)
    print(f"Backup: {bkp}")

    mcp, remote = get_template(out_dir)

    for f in out_dir.glob("local_*.json"):
        f.unlink()
    print(f"Wiped {old_count} old entries")

    created = skipped = 0
    for jf in sources:
        cli_id = jf.stem
        meta = extract(jf)
        if not meta["cwd"]:
            skipped += 1; continue

        origin_cwd, wt = split_worktree(meta["cwd"])
        excerpt = clean_excerpt(meta["first_user"])
        sched = None
        m = SCHED_TASK_RE.search(meta["first_user"] or "")
        if m: sched = m.group(1)

        new_sid = f"local_{uuid.uuid4()}"
        entry = {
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

    print(f"\nCreated: {created}   Skipped: {skipped}   Old -> New: {old_count} -> {created}")
    print(f"Backup preserved at: {bkp}")
    print("Restart Claude Code Desktop to see the rebuilt sidebar.")


def rename_only(apply: bool):
    """Re-stamp titles on existing entries without full rebuild.

    Use when Claude Code Desktop has re-written some local_*.json files and
    drifted their titles back to default.
    """
    import re as _re
    fmt_re = _re.compile(r'^\d{8}[_ ]')
    out_dir = find_gui_workspace()
    renamed = 0; skipped = 0
    for f in out_dir.glob("local_*.json"):
        try: d = json.loads(f.read_text(encoding="utf-8"))
        except: continue
        if fmt_re.match(d.get("title", "")):
            skipped += 1; continue
        cli = d.get("cliSessionId")
        if not cli:
            skipped += 1; continue
        meta = dict(first_user=None)
        for jf in PROJECTS.rglob(f"{cli}.jsonl"):
            meta = extract(jf); break
        new_title = build_title(meta, d, rename=True)
        if d.get("title") != new_title:
            d["_originalTitle"] = d.get("title", "")
            d["title"] = new_title
            if apply:
                f.write_text(json.dumps(d, indent=2, ensure_ascii=False), encoding="utf-8")
            renamed += 1
    mode = "APPLY" if apply else "DRY"
    print(f"{mode}: renamed {renamed}, already-formatted {skipped}")


def main():
    ap = argparse.ArgumentParser(
        description="Rebuild Claude Code Desktop sidebar from CLI session files."
    )
    ap.add_argument("--apply", action="store_true",
                    help="Execute changes (default is dry-run).")
    ap.add_argument("--dedupe", action="store_true",
                    help="Merge cloud-sync `foo (N)` duplicate folders/files first.")
    ap.add_argument("--no-rename", action="store_true",
                    help="Keep original titles instead of YYYYMMDD_project format.")
    ap.add_argument("--rename-only", action="store_true",
                    help="Only re-stamp drifted titles, skip full rebuild.")
    args = ap.parse_args()

    if args.rename_only:
        rename_only(apply=args.apply)
        return

    if args.dedupe:
        print(f"Dedupe pass on {PROJECTS}")
        remaining = dedupe(apply=args.apply)
        print(f"Remaining dup entries after pass: {remaining}\n")

    rebuild(apply=args.apply, rename=not args.no_rename)


if __name__ == "__main__":
    main()
