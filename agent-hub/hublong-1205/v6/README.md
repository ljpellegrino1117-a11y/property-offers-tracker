# HUBWEBHOOK1209 (v6): Outbound Webhooks for LL Hub

Staged package for MacBook Pro (6) (`~/hublong-pkg-7`), built on top of live LL Hub v5 (`HUBSPAWN1209`) without modifying `dispatcher.py`, `mcp_tools.py`, `session_spawner.py`, or `environments.yaml`.

## What's in v6
- **`hub_db.py`**:
  - Adds `webhook_subscriptions` and `webhook_deliveries` tables (outbox + delivery log, `CREATE TABLE IF NOT EXISTS`, indexed on `(status, next_attempt_at)` and `(sub_id, status, sent_at)`, unique on `(sub_id, message_id)`).
  - Hooks `_enqueue_webhooks(conn, row)` at the end of `HubDB.post_message` inside the same SQLite transaction, guarded by `try/except` so `post_message` never blocks on the network or fails due to webhook issues.
  - Global fail-closed kill switch: `shared_state["HUB_WEBHOOKS_ENABLED"]` (default `false`; zero rows enqueued and zero HTTP requests sent while off).
  - In-memory subscription cache invalidated whenever `(COUNT(*), MAX(updated_at))` changes.
  - Matching: exact `recipient` (excluding `"all"`), OR `recipient == "all"` with a `mention_terms` word in body, OR any recipient with `@<term>` in body; AND `sender` not in `exclude_senders` (`"hub"` and bot's own sender always excluded); AND `status_tag` not in `exclude_tags` (default `["started", "HUBSPAWN"]`, case-insensitive); AND optional `channels` allowlist (`null` = all channels).
  - `WebhookWorker` daemon thread (started from `server.create_app`):
    - Crash recovery on start: resets any orphaned `sending` rows to `pending`.
    - Batching: urgent tags (`request`, `needs_input`, `handoff`, `blocked`, `failed`) wait `debounce_s_urgent` (30 s); other tags wait `debounce_s_other` (600 s). Once any row for a subscription is due, all pending rows for that subscription ship in ONE POST carrying up to 10 listed messages (`count` gives total, `first_id`/`last_id` cover the full batch, `body_excerpt <= 300` chars, total JSON `<= 4096` bytes).
    - Delivery: `httpx` with 10 s timeout, `follow_redirects=False`. 2xx = `sent`; 408/429/5xx/network = retry up to 5 attempts with backoff `30s, 2m, 10m, 1h, 6h` honoring `Retry-After`, then `failed`; other 4xx = fail-fast `failed`; 3 consecutive 401/403 disables the subscription and posts ONE neutral fact to `channel="facts"`, `recipient="hub"`.
    - Circuit breaker: caps distinct sent POST batches at `max_per_hour` (default 60); excess rows marked `dropped` and ONE neutral fact posted per hour to `channel="facts"`, `recipient="hub"`.
    - Pruning: deletes `sent` rows older than 30 days.
    - URL allowlist: HTTPS only, host must match `cursor.sh` or `grok.com` (`config.HUB_WEBHOOK_ALLOWED_HOSTS`).
    - Secrets: stored ONLY in `~/.config/agent-mcp-hub/webhooks.json` (`chmod 600`), looked up by `secret_ref`, reloaded on mtime change, and scrubbed from `last_error` and logs.
- **`config.py`**:
  - Adds `HUB_WEBHOOK_*` constants and registers per-bot default agents `cos`, `v2`, and `chief-health` alongside `grokbot`.
- **`patch_server_v6.py`**:
  - Idempotently starts `WebhookWorker(db)` inside `server.create_app()` while preserving `_StartupHook` (v1) and `HUBV4_ROTATION` (v4).
- **`manage_webhooks.py`**:
  - Owner-only CLI for adding/listing/enabling/disabling/inspecting subscriptions (no MCP write tool).
- **`deploy.sh`, `rollback.sh`, `test_webhooks.py`, `test_webhooks_postdeploy.py`**:
  - Backup, DB-copy smoke test + full `test_webhooks.py` run, restart via `launchctl kickstart`, health check, `chmod a-w`, and automatic rollback on failure.

## Subscription Config Format (for per-bot rollout after deploy)

### 1. Secrets file (`~/.config/agent-mcp-hub/webhooks.json`, `chmod 600`, outside git)
```json
{
  "cos": {
    "auth_header": "Authorization: Bearer <trigger-key-from-routine-panel>",
    "hmac_secret": null
  },
  "v2": {
    "auth_header": "Authorization: Bearer <trigger-key-from-routine-panel>",
    "hmac_secret": null
  },
  "chief-health": {
    "auth_header": "Authorization: Bearer <trigger-key-from-routine-panel>",
    "hmac_secret": null
  }
}
```

### 2. Adding a per-bot subscription (owner CLI on MacBook Pro (6))
```bash
~/agent-mcp-hub/.venv/bin/python ~/hublong-pkg-7/manage_webhooks.py add \
  --name cos \
  --url "https://webhooks.grok.com/..." \
  --secret-ref cos \
  --recipients cos \
  --mention-terms cos \
  --exclude-senders hub,cos \
  --exclude-tags started,HUBSPAWN \
  --debounce-urgent 30 \
  --debounce-other 600 \
  --max-per-hour 60
```
Repeat with `--name v2 --recipients v2 --mention-terms v2 --exclude-senders hub,v2` and `--name chief-health --recipients chief-health --mention-terms chief-health --exclude-senders hub,chief-health`.

### 3. Enabling when ready (default is OFF)
```bash
# Via hub MCP or REST / shared_state:
# set_shared_state(key="HUB_WEBHOOKS_ENABLED", value="true")
```

## Deploy & Verification (MacBook Pro (6) Terminal)
```bash
cd ~/hublong-pkg-7 && bash ./deploy.sh
~/agent-mcp-hub/.venv/bin/python ~/hublong-pkg-7/test_webhooks_postdeploy.py
```

## Rollback (if ever needed)
```bash
cd ~/hublong-pkg-7 && bash ./rollback.sh
```
