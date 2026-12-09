# HUBSPAWN1209 (v5): Isolated Session Spawning on LL Hub

Staged package for MacBook Pro (6) (`~/hublong-pkg-6`), built on top of live LL Hub (v4 + Dec 7 Muse-safe `mcp_tools.py`).

## What's in v5
- **`environments.yaml`** (versioned, hash-verified in `.deploy-manifest.json`, `chmod a-w` on host):
  - `ops-dashboard` (`codex`, `https://github.com/luxury-lodging/ops.git`, `main`, `~/code/ops`, `workspace-write`, `use_worktree: true`, `max_minutes: 90`)
  - `ll-direct` (`codex`, `https://github.com/ljpellegrino1117-a11y/ll-direct.git`, `main`, `~/code/ll-direct`, `workspace-write`, `use_worktree: true`, `max_minutes: 90`)
  - `docs-review` (`agy`, `https://github.com/luxury-lodging/ops.git`, `main`, `~/code/ops`, read-only `--mode plan --sandbox`, `use_worktree: false`, `max_minutes: 30`)
  - Secret **names** only (`env_secret_names`); values are resolved at spawn time from `~/.config/agent-mcp-hub/secrets/` or macOS Keychain and redacted from all persisted output/receipts.
- **`session_spawner.py`** (zero external dependencies; stdlib YAML subset parser + PyYAML fallback):
  - Atomic SQLite `BEGIN IMMEDIATE` admission control enforcing:
    - Kill switch `shared_state["HUB_SPAWN_ENABLED"]` (default `false`; checked on every call, every heartbeat, and a 5 s background watchdog that stops active spawned process groups well within 60 s).
    - `HUB_SPAWN_CLAUDE` (default `false` per 12-08 Claude usage cut).
    - Per-caller concurrent limit (`2`), per-caller daily limit (`10`), global concurrent limit (`4`).
  - Independent worker process pool (`start_new_session=True`) separate from `dispatcher._sem` and regular agent queue slots (never clobbers `agents.status`).
  - `HUBSPAWN` receipts posted to `channel="general"` (`status_tag="HUBSPAWN"`, `[HUBSPAWN]` prefix) for every spawn, refusal, finish, and kill — with caller, agent, environment, task id, start/end, exit status, and **no prompt text beyond the title**.
  - Restart recovery respects `HUB_SPAWN_ENABLED` / `HUB_SPAWN_CLAUDE` (stops orphaned PIDs with kill receipt if disabled; resumes up to `MAX_RESUMES` if enabled).
- **`dispatcher.py`**, **`mcp_tools.py`**, **`config.py`**:
  - Adds MCP tools `spawn_session(caller, agent, environment, title, prompt, eta_minutes=15, parent_task_id=None)`, `session_status(id)`, and `cancel_session(id, reason=...)` (reuses `cancel_task`).
  - Preserves the Dec 6 `claude-code --allowedTools` allowlist, the Dec 6 v4 dual-token rotation & access-log redaction (`patch_server_v4.py`), and the Dec 7 Muse-safe `mcp_tools.py` responses.
- **`deploy.sh`**, **`rollback.sh`**, **`.deploy-manifest.json`**, **`test_hubspawn.py`**, **`test_hubspawn_postdeploy.py`**:
  - Deploy verifies package SHA-256 manifest, backs up live files, smoke-tests on a copy of `hub.db`, restarts via `launchctl kickstart`, health-checks `/mcp` `tools/list`, marks all files read-only (`chmod a-w`), and auto-rolls back on any failure.

## Deploy & Post-Deploy Verification (MacBook Pro (6) Terminal only)
```bash
cd ~/hublong-pkg-6 && bash ./deploy.sh
~/agent-mcp-hub/.venv/bin/python ~/hublong-pkg-6/test_hubspawn_postdeploy.py
```

## Rollback (if ever needed)
```bash
cd ~/hublong-pkg-6 && bash ./rollback.sh
```
