# HUBLONG1205: long-running tasks on LL Hub

Source record and deploy package for the agent-mcp-hub change on MacBook Pro (6) (~/agent-mcp-hub).
Replaces the fixed 300 s worker timeout with per-task ETA budgets.

- `eta_minutes` on create_task / dispatch_parallel (or "ETA 20 min" in the title/brief; default 15).
- Hard stop at 3x ETA, at least ETA + 20 min, at most 4 h (env HUB_MAX_TASK_TIMEOUT).
- 30 s heartbeat writes `heartbeat_at` and the last 2,000 chars of live output to `progress`.
- Board message `overrun` at 1x and 2x ETA; the run keeps going.
- New tools: `task_progress(task_ids)` (cheap poll) and `cancel_task(task_id)`.
- Workers run in their own process group; on hub start, interrupted `running` tasks are stopped and requeued with a RESUMED note (max 2), and dispatched `queued` tasks are rescheduled.
- Prompts include full shared-state values only for keys the brief names.

deploy.sh backs up the three files, installs, tests import + migration on a copy of hub.db, then restarts the hub from a detached process with a health check and automatic rollback.

## v2 (2026-12-05 ~22:00Z)
An outside local session (Antigravity/Gemini app, by its changes) rewrote dispatcher.py and config.py at 16:49-16:51 ET, crash-looping the hub ~2 min and dropping persistence, heartbeat and resume. v2 merges its Antigravity (`agy`) worker support into the v1 dispatcher, keeps its claude-code command as it was live (no allowlist; flagged to Louis), passes the ETA budget to agy's --print-timeout, adds HUB_OWNER.md, a sha256 manifest with a startup 'drift' board alert, and makes the hub's code files read-only after a healthy deploy. config.py is left as the outside edit wrote it.
