#!/bin/bash
# HUBWEBHOOK1209 v6 deploy (outbound webhooks outbox + daemon worker + per-bot recipients cos/v2/chief-health).
# Preserves v5 (HUBSPAWN1209) and v4 (HUBLEAK1206) without editing dispatcher.py, mcp_tools.py, or session_spawner.py.
# Run from Terminal on MacBook Pro (6): cd ~/hublong-pkg-7 && bash ./deploy.sh
set -u
HUB=$HOME/agent-mcp-hub
PKG=$(cd "$(dirname "$0")" && pwd)
PY=$HUB/.venv/bin/python
LOG=$HOME/.local/share/agent-mcp-hub/logs/hublong-deploy.log

ALL_FILES="dispatcher.py mcp_tools.py server.py config.py hub_db.py session_spawner.py environments.yaml"
TOUCHED_FILES="config.py hub_db.py server.py"

say(){ echo "$*" | tee -a "$LOG"; }
say "=== deploy v6 (HUBWEBHOOK1209) $(date -u +%FT%TZ) on $(scutil --get ComputerName)"
[ "$(scutil --get ComputerName)" = "MacBook Pro (6)" ] || { say "WRONG MAC, abort"; exit 2; }

if [ -f "$PKG/.deploy-manifest.json" ]; then
  $PY - "$PKG" <<'PYEOF' | tee -a "$LOG"
import hashlib, json, sys
from pathlib import Path
pkg = Path(sys.argv[1])
m = json.loads((pkg / ".deploy-manifest.json").read_text())
bad = [f for f, d in m.items() if not (pkg / f).exists() or hashlib.sha256((pkg / f).read_bytes()).hexdigest() != d]
if bad:
    print("PACKAGE MANIFEST MISMATCH:", ", ".join(bad))
    sys.exit(1)
print("package manifest verified:", len(m), "files ok")
PYEOF
  [ "${PIPESTATUS[0]}" = 0 ] || { say "PACKAGE CHECKSUM FAILED, abort"; exit 2; }
fi

cd "$HUB" || exit 2
BK=$HUB/backup-hublong-$(date +%Y%m%d%H%M%S)
mkdir -p "$BK"
for f in $ALL_FILES HUB_OWNER.md .deploy-manifest.json; do
  [ -f "$HUB/$f" ] && cp "$HUB/$f" "$BK/$f"
done
say "backup in $BK"

if [ -f .deploy-manifest.json ]; then
  $PY - <<'PYEOF' | tee -a "$LOG"
import hashlib, json
from pathlib import Path
m = json.load(open(".deploy-manifest.json"))
bad = [f for f, d in m.items() if not Path(f).exists() or hashlib.sha256(open(f, "rb").read()).hexdigest() != d]
print("DRIFT since last deploy (copies kept in backup):", ", ".join(bad) if bad else "none")
PYEOF
fi

restore(){
  chmod u+w $TOUCHED_FILES HUB_OWNER.md .deploy-manifest.json 2>/dev/null
  for f in $TOUCHED_FILES; do
    [ -f "$BK/$f" ] && cp "$BK/$f" "$HUB/$f"
  done
  [ -f "$BK/HUB_OWNER.md" ] && cp "$BK/HUB_OWNER.md" "$HUB/HUB_OWNER.md"
  [ -f "$BK/.deploy-manifest.json" ] && cp "$BK/.deploy-manifest.json" "$HUB/.deploy-manifest.json"
  chmod a-w $ALL_FILES HUB_OWNER.md .deploy-manifest.json 2>/dev/null
  say "RESTORED from $BK"
}

chmod u+w $TOUCHED_FILES HUB_OWNER.md .deploy-manifest.json 2>/dev/null
cp "$PKG"/config.py "$PKG"/hub_db.py "$PKG"/HUB_OWNER.md "$HUB"/ \
  && $PY "$PKG"/patch_server.py "$HUB"/server.py | tee -a "$LOG" \
  && $PY "$PKG"/patch_server_v4.py "$HUB"/server.py | tee -a "$LOG" \
  && $PY "$PKG"/patch_server_v6.py "$HUB"/server.py | tee -a "$LOG" \
  || { restore; exit 3; }

T=$(mktemp -d)
trap 'rm -rf "$T"' EXIT
sqlite3 "$HOME/.local/share/agent-mcp-hub/hub.db" ".backup $T/copy.db" || { restore; exit 4; }

HUB_DB_PATH=$T/copy.db $PY - <<PYEOF 2>&1 | tee -a "$LOG"
from pathlib import Path
import asyncio, sqlite3
import config, server, dispatcher, session_spawner
from hub_db import HubDB, WebhookWorker
from mcp.server.mcpserver import MCPServer
from mcp_tools import register_hub_tools

db = HubDB(Path("$T/copy.db"))
d = dispatcher.WorkerDispatcher(db)
assert hasattr(d, "startup") and "antigravity" in dispatcher.CLI_AGENT_NAMES
assert getattr(server.HubAuthMiddleware.__call__, "__name__", "") == "_v4_call", "v4 auth/redaction not installed"
assert hasattr(server.app, "webhook_worker") and isinstance(server.app.webhook_worker, WebhookWorker), "v6 webhook_worker missing"
assert server.app.webhook_worker.is_alive(), "v6 webhook_worker daemon thread not alive"
server.app.webhook_worker.stop(timeout=2.0)

# Verify HUBWEBHOOK1209 schema, defaults, kill switch off, and per-bot agents
assert config.HUB_WEBHOOK_ALLOWED_HOSTS == ("cursor.sh", "grok.com")
assert db.is_webhooks_enabled() is False, "HUB_WEBHOOKS_ENABLED must default false"
agent_names = {a["name"] for a in db.list_agents()}
assert {"cos", "v2", "chief-health", "grokbot"}.issubset(agent_names), f"missing per-bot agents: {agent_names}"
with db._conn() as conn:
    tables = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    assert {"webhook_subscriptions", "webhook_deliveries"}.issubset(tables)
    msg_cnt = conn.execute("SELECT COUNT(*) AS c FROM messages").fetchone()["c"]

# Confirm posting a message with kill switch off creates zero deliveries
db.post_message(sender="muse", recipient="cos", status_tag="request", body="smoke test while off")
assert len(db.list_webhook_deliveries()) == 0, "deliveries must remain empty while HUB_WEBHOOKS_ENABLED is false"

# Confirm v5 MCP tools intact and no webhook MCP write tool added
mcp = MCPServer(name="smoke")
register_hub_tools(mcp, db, d)
names = {t.name for t in asyncio.run(mcp.list_tools())}
for req in ("spawn_session", "session_status", "cancel_session", "task_progress", "cancel_task", "post_message"):
    assert req in names, f"missing MCP tool: {req}"
for forbidden in ("add_webhook", "create_webhook", "subscribe_webhook"):
    assert forbidden not in names, f"unexpected MCP write tool: {forbidden}"

print(f"import+migrate+v6 smoke ok; messages_preserved={msg_cnt}; webhooks_enabled=False; workers={sorted(d.available_cli_agents())}")
PYEOF
[ "${PIPESTATUS[0]}" = 0 ] || { say "IMPORT/SMOKE TEST FAILED"; restore; exit 5; }

say "running test_webhooks.py suite"
PYTHONPATH="$HUB" $PY "$PKG/test_webhooks.py" -v 2>&1 | tee -a "$LOG"
[ "${PIPESTATUS[0]}" = 0 ] || { say "WEBHOOK UNIT/INTEGRATION TESTS FAILED"; restore; exit 5; }

$PY - <<PYEOF
import hashlib, json
fs = "$ALL_FILES".split()
json.dump({f: hashlib.sha256(open(f, "rb").read()).hexdigest() for f in fs}, open(".deploy-manifest.json", "w"), indent=1)
PYEOF

say "manifest written; restarting hub"
launchctl kickstart -k "gui/$(id -u)/com.louis.agent-mcp-hub" || { say "kickstart failed"; restore; exit 6; }

TOK=$(cat "$HOME/.config/agent-mcp-hub/secret.token")
ok=0
for i in $(seq 1 20); do
  sleep 3
  RESP=$(curl -s -m 5 -X POST http://127.0.0.1:8787/mcp \
    -H "Authorization: Bearer $TOK" \
    -H 'Content-Type: application/json' \
    -H 'Accept: application/json, text/event-stream' \
    -d '{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{}}')
  if echo "$RESP" | grep -q spawn_session && echo "$RESP" | grep -q task_progress && echo "$RESP" | grep -q post_message; then
    ok=1
    break
  fi
done

post(){
  curl -s -m 5 -X POST http://127.0.0.1:8787/api/messages \
    -H "Authorization: Bearer $TOK" \
    -H 'Content-Type: application/json' \
    -d "{\"sender\":\"hub\",\"recipient\":\"claude-code-cloud\",\"status_tag\":\"$1\",\"body\":\"$2\"}" >/dev/null
}

if [ $ok = 1 ]; then
  chmod a-w $ALL_FILES HUB_OWNER.md .deploy-manifest.json
  say "HEALTH OK. Hub files (v6) are now read-only; manifest written."
  ADM=$(curl -s -m 5 -X POST http://127.0.0.1:8787/api/admin/token -H "Authorization: Bearer $TOK" -H 'Content-Type: application/json' -d '{"action":"status"}')
  say "admin endpoint: $ADM"
  $PY "$PKG"/scrub_logs.py 2>&1 | tee -a "$LOG"; SCRUB=${PIPESTATUS[0]}
  say "log scrub exit $SCRUB (0 = no token left in any hub log)"
  post done "HUBWEBHOOK1209 v6 deployed: outbound webhook outbox + daemon worker + per-bot recipients (cos, v2, chief-health); HUB_WEBHOOKS_ENABLED=false default, 0 subscriptions; v5 spawn + v4 log redaction intact (scrub exit $SCRUB). Files read-only. Backup $BK"
  say "Next: run post-deploy verification with: $PY $PKG/test_webhooks_postdeploy.py"
else
  say "HEALTH FAILED, rolling back"
  restore
  launchctl kickstart -k "gui/$(id -u)/com.louis.agent-mcp-hub"
  sleep 15
  post failed "HUBWEBHOOK1209 v6 deploy failed health check; rolled back to $BK"
  exit 7
fi
