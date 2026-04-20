# Claude Code Session Rebuild

Rebuild your Claude Code Desktop sidebar from CLI session files. One command, sixty seconds, any OS.

## The Problem

If you use Claude Code on multiple machines with cloud-synced session storage (Google Drive, OneDrive, Dropbox), your Desktop GUI sidebar drifts:

- **"(no message)"** entries everywhere
- **Duplicate sessions** from sync collisions (`project (1)`, `project (2)`)
- **Missing sessions** that exist in CLI but don't show in Desktop
- **Broken titles** that reset to defaults after Desktop restarts

The CLI stores sessions as `.jsonl` files under `~/.claude/projects/`. The Desktop app maintains a separate index of `local_*.json` entries. When cloud sync creates duplicates or the index gets stale, the two diverge. This tool reconciles them.

## What It Does

1. **Dedupe** (optional): Merges `foo (N)` collision copies created by cloud sync. Keeps the larger file on size conflicts.
2. **Backup**: Copies the current GUI session directory to `~/backups/` before touching anything.
3. **Rebuild**: Walks every `<project>/<session>.jsonl`, extracts metadata (timestamps, model, cwd, worktree info, turn count), and generates fresh GUI index entries.
4. **Rename**: Standardizes titles to `YYYYMMDD_project_branch -- first message excerpt` format.

Subagent traces are automatically excluded from the sidebar.

## Usage

```bash
# Always dry-run first
python rebuild_claude_code_gui.py

# Apply the rebuild
python rebuild_claude_code_gui.py --apply

# Dedupe cloud-sync collisions first, then rebuild
python rebuild_claude_code_gui.py --apply --dedupe

# Only fix drifted titles (no full rebuild)
python rebuild_claude_code_gui.py --apply --rename-only

# Rebuild but keep original titles
python rebuild_claude_code_gui.py --apply --no-rename
```

Restart Claude Code Desktop after running. The app caches the sidebar index in memory.

## Requirements

- Python 3.8+
- No external dependencies (stdlib only)

## Platforms

- **Windows**: Reads GUI index from `%APPDATA%/Claude/claude-code-sessions/`
- **macOS**: Reads GUI index from `~/Library/Application Support/Claude/claude-code-sessions/`
- **Linux**: Claude Code Desktop not yet available on Linux (CLI-only). The dedupe and rename features still work on the CLI project store.

## How It Works

Claude Code stores session data in two places:

| Location | Format | Used by |
|----------|--------|---------|
| `~/.claude/projects/<project>/<uuid>.jsonl` | One JSON object per line (messages, metadata) | CLI |
| `<appdata>/Claude/claude-code-sessions/<workspace>/<group>/local_*.json` | Single JSON object per session (index entry) | Desktop GUI sidebar |

The CLI `.jsonl` files are the source of truth. This tool reads them and regenerates the Desktop index entries, preserving the link via `cliSessionId`.

## Safety

- **Dry-run by default**: Without `--apply`, nothing is modified.
- **Always backs up**: The current GUI state is copied to `~/backups/claude_gui_before_rebuild_<timestamp>/` before any changes.
- **Idempotent**: Safe to re-run multiple times.
- **No network access**: Operates entirely on local files.

## License

MIT
