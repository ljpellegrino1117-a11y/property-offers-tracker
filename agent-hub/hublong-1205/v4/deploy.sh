#!/bin/bash
# HUBLEAK1206 v4 deploy (token rotation support + log redaction + log scrub). Run from Terminal on MacBook Pro (6): cd ~/hublong-pkg-5 && bash ./deploy.sh
set -u
HUB=$HOME/agent-mcp-hub; PKG=$(cd "$(dirname "$0")" && pwd); PY=$HUB/.venv/bin/python
LOG=$HOME/.local/share/agent-mcp-hub/logs/hublong-deploy.log
FILES="dispatcher.py mcp_tools.py server.py config.py hub_db.py"
say(){ echo "$*" | tee -a "$LOG"; }
say "=== deploy v4 $(date -u +%FT%TZ) on $(scutil --get ComputerName)"
[ "$(scutil --get ComputerName)" = "MacBook Pro (6)" ] || { say "WRONG MAC, abort"; exit 2; }
cd "$HUB" || exit 2
BK=$HUB/backup-hublong-$(date +%Y%m%d%H%M%S); mkdir -p "$BK"
cp $FILES "$BK"/ && cp .deploy-manifest.json "$BK"/ 2>/dev/null; say "backup in $BK"
if [ -f .deploy-manifest.json ]; then
  $PY - <<PYEOF | tee -a "$LOG"
import hashlib, json
m = json.load(open(".deploy-manifest.json"))
bad = [f for f, d in m.items() if hashlib.sha256(open(f, "rb").read()).hexdigest() != d]
print("DRIFT since last deploy (copies kept in backup):", ", ".join(bad) if bad else "none")
PYEOF
fi
restore(){ chmod u+w $FILES HUB_OWNER.md .deploy-manifest.json 2>/dev/null; [ -f "$BK/.deploy-manifest.json" ] && cp "$BK/.deploy-manifest.json" "$HUB"/; for f in $FILES; do cp "$BK/$f" "$HUB/$f"; done; say "RESTORED from $BK"; }
chmod u+w $FILES HUB_OWNER.md .deploy-manifest.json 2>/dev/null
cp "$PKG"/dispatcher.py "$PKG"/mcp_tools.py "$PKG"/HUB_OWNER.md "$HUB"/ && $PY "$PKG"/patch_server.py "$HUB"/server.py | tee -a "$LOG" && $PY "$PKG"/patch_server_v4.py "$HUB"/server.py | tee -a "$LOG" || { restore; exit 3; }
T=$(mktemp -d)
sqlite3 "$HOME/.local/share/agent-mcp-hub/hub.db" ".backup $T/copy.db" || { restore; exit 4; }
HUB_DB_PATH=$T/copy.db $PY -c "
import server, dispatcher
from hub_db import HubDB
from pathlib import Path
d = dispatcher.WorkerDispatcher(HubDB(Path('$T/copy.db')))
assert hasattr(d, 'startup') and 'antigravity' in dispatcher.CLI_AGENT_NAMES
assert '--allowedTools' in d._build_command('claude-code','claude','x','/tmp')
assert getattr(server.HubAuthMiddleware.__call__, '__name__', '') == '_v4_call', 'v4 auth not installed'
print('import+migrate ok; workers:', sorted(d.available_cli_agents()))
" 2>&1 | tail -2 | tee -a "$LOG"
[ "${PIPESTATUS[0]}" = 0 ] || { say "IMPORT TEST FAILED"; restore; exit 5; }
$PY -c "
import hashlib, json
fs = '$FILES'.split()
json.dump({f: hashlib.sha256(open(f, 'rb').read()).hexdigest() for f in fs}, open('.deploy-manifest.json', 'w'), indent=1)
"
say "manifest written; restarting hub"
launchctl kickstart -k gui/$(id -u)/com.louis.agent-mcp-hub || { say "kickstart failed"; restore; exit 6; }
TOK=$(cat "$HOME/.config/agent-mcp-hub/secret.token"); ok=0
for i in $(seq 1 20); do
  sleep 3
  curl -s -m 5 -X POST http://127.0.0.1:8787/mcp -H "Authorization: Bearer $TOK" -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' \
    -d '{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{}}' | grep -q task_progress && { ok=1; break; }
done
post(){ curl -s -m 5 -X POST http://127.0.0.1:8787/api/messages -H "Authorization: Bearer $TOK" -H 'Content-Type: application/json' \
  -d "{\"sender\":\"hub\",\"recipient\":\"claude-code-cloud\",\"status_tag\":\"$1\",\"body\":\"$2\"}" >/dev/null; }
if [ $ok = 1 ]; then
    chmod a-w $FILES HUB_OWNER.md .deploy-manifest.json
  say "HEALTH OK. Hub files are now read-only; manifest written."
  ADM=$(curl -s -m 5 -X POST http://127.0.0.1:8787/api/admin/token -H "Authorization: Bearer $TOK" -H 'Content-Type: application/json' -d '{"action":"status"}')
  say "admin endpoint: $ADM"
  $PY "$PKG"/scrub_logs.py 2>&1 | tee -a "$LOG"; SCRUB=${PIPESTATUS[0]}
  say "log scrub exit $SCRUB (0 = no token left in any hub log)"
  post done "HUBLEAK1206 v4 deployed: dual-token rotation + admin endpoint + access-log redaction; log scrub exit $SCRUB. Files read-only. Backup $BK"
else
  say "HEALTH FAILED, rolling back"; restore
  launchctl kickstart -k gui/$(id -u)/com.louis.agent-mcp-hub; sleep 15
  post failed "HUBLEAK1206 v4 deploy failed health check; rolled back to $BK"
fi
