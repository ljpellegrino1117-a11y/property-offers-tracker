#!/bin/bash
# HUBSPAWN1209 v5 deploy (session spawning + environments.yaml + kill switch + per-caller limits + receipts).
# Run from Terminal on MacBook Pro (6): cd ~/hublong-pkg-6 && bash ./deploy.sh
set -u
HUB=$HOME/agent-mcp-hub
PKG=$(cd "$(dirname "$0")" && pwd)
PY=$HUB/.venv/bin/python
LOG=$HOME/.local/share/agent-mcp-hub/logs/hublong-deploy.log

OLD_FILES="dispatcher.py mcp_tools.py server.py config.py hub_db.py"
NEW_FILES="session_spawner.py environments.yaml"
ALL_FILES="$OLD_FILES $NEW_FILES"

say(){ echo "$*" | tee -a "$LOG"; }
say "=== deploy v5 (HUBSPAWN1209) $(date -u +%FT%TZ) on $(scutil --get ComputerName)"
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
  chmod u+w $ALL_FILES HUB_OWNER.md .deploy-manifest.json 2>/dev/null
  for f in $OLD_FILES; do
    [ -f "$BK/$f" ] && cp "$BK/$f" "$HUB/$f"
  done
  for f in $NEW_FILES; do
    if [ -f "$BK/$f" ]; then
      cp "$BK/$f" "$HUB/$f"
    else
      rm -f "$HUB/$f"
    fi
  done
  [ -f "$BK/HUB_OWNER.md" ] && cp "$BK/HUB_OWNER.md" "$HUB/HUB_OWNER.md"
  [ -f "$BK/.deploy-manifest.json" ] && cp "$BK/.deploy-manifest.json" "$HUB/.deploy-manifest.json"
  chmod a-w $OLD_FILES HUB_OWNER.md .deploy-manifest.json 2>/dev/null
  say "RESTORED from $BK"
}

chmod u+w $ALL_FILES HUB_OWNER.md .deploy-manifest.json 2>/dev/null
cp "$PKG"/config.py "$PKG"/dispatcher.py "$PKG"/mcp_tools.py "$PKG"/session_spawner.py "$PKG"/environments.yaml "$PKG"/HUB_OWNER.md "$HUB"/ \
  && $PY "$PKG"/patch_server.py "$HUB"/server.py | tee -a "$LOG" \
  && $PY "$PKG"/patch_server_v4.py "$HUB"/server.py | tee -a "$LOG" \
  || { restore; exit 3; }

T=$(mktemp -d)
trap 'rm -rf "$T"' EXIT
sqlite3 "$HOME/.local/share/agent-mcp-hub/hub.db" ".backup $T/copy.db" || { restore; exit 4; }

HUB_DB_PATH=$T/copy.db $PY - <<PYEOF 2>&1 | tee -a "$LOG"
from pathlib import Path
import asyncio
import config, server, dispatcher, session_spawner
from hub_db import HubDB
from mcp.server.mcpserver import MCPServer
from mcp_tools import register_hub_tools

db = HubDB(Path("$T/copy.db"))
d = dispatcher.WorkerDispatcher(db)
assert hasattr(d, "startup") and "antigravity" in dispatcher.CLI_AGENT_NAMES
assert "--allowedTools" in d._build_command("claude-code", "claude", "x", "/tmp")
assert getattr(server.HubAuthMiddleware.__call__, "__name__", "") == "_v4_call", "v4 auth/redaction not installed"
envs = {e["name"] for e in d.spawner.list_environments()}
assert {"ops-dashboard", "ll-direct", "docs-review"}.issubset(envs), f"missing envs: {envs}"
assert config.HUB_SPAWN_MAX_PER_CALLER_CONCURRENT == 2
assert config.HUB_SPAWN_MAX_PER_CALLER_DAILY == 10
assert config.HUB_SPAWN_MAX_GLOBAL_CONCURRENT == 4
assert config.HUB_SPAWN_CLAUDE is False
assert d.spawner.is_spawn_enabled() is False, "HUB_SPAWN_ENABLED must default false"
mcp = MCPServer(name="smoke")
register_hub_tools(mcp, db, d)
names = {t.name for t in asyncio.run(mcp.list_tools())}
for req in ("spawn_session", "session_status", "cancel_session", "task_progress", "cancel_task"):
    assert req in names, f"missing MCP tool: {req}"
print("import+migrate+v5 smoke ok; envs:", sorted(envs), "workers:", sorted(d.available_cli_agents()))
PYEOF
[ "${PIPESTATUS[0]}" = 0 ] || { say "IMPORT/SMOKE TEST FAILED"; restore; exit 5; }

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
  if echo "$RESP" | grep -q spawn_session && echo "$RESP" | grep -q session_status && echo "$RESP" | grep -q cancel_session && echo "$RESP" | grep -q task_progress; then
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
  say "HEALTH OK. Hub files (v5) are now read-only; manifest written."
  ADM=$(curl -s -m 5 -X POST http://127.0.0.1:8787/api/admin/token -H "Authorization: Bearer $TOK" -H 'Content-Type: application/json' -d '{"action":"status"}')
  say "admin endpoint: $ADM"
  $PY "$PKG"/scrub_logs.py 2>&1 | tee -a "$LOG"; SCRUB=${PIPESTATUS[0]}
  say "log scrub exit $SCRUB (0 = no token left in any hub log)"
  post done "HUBSPAWN1209 v5 deployed: spawn_session/session_status/cancel_session + environments.yaml + kill switch (HUB_SPAWN_ENABLED=false default) + limits + HUBSPAWN receipts; v4 log redaction intact (scrub exit $SCRUB). Files read-only. Backup $BK"
  say "Next: run post-deploy test with: $PY $PKG/test_hubspawn_postdeploy.py"
else
  say "HEALTH FAILED, rolling back"
  restore
  launchctl kickstart -k "gui/$(id -u)/com.louis.agent-mcp-hub"
  sleep 15
  post failed "HUBSPAWN1209 v5 deploy failed health check; rolled back to $BK"
  exit 7
fi
