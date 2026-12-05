#!/bin/bash
# HUBLONG1205 deploy: ETA-based task budgets, heartbeat/progress, overrun alerts, cancel, restart recovery.
set -u
HUB=$HOME/agent-mcp-hub; PKG=$(cd "$(dirname "$0")" && pwd); PY=$HUB/.venv/bin/python
LOG=$HOME/.local/share/agent-mcp-hub/logs/hublong-deploy.log
exec > >(tee -a "$LOG") 2>&1
echo "=== deploy $(date -u +%FT%TZ) on $(scutil --get ComputerName)"
[ "$(scutil --get ComputerName)" = "MacBook Pro (6)" ] || { echo "WRONG MAC, abort"; exit 2; }
cd "$HUB" || exit 2
if grep -q HUBLONG1205 dispatcher.py && grep -q task_progress mcp_tools.py && grep -q _StartupHook server.py; then
  echo "ALREADY DEPLOYED; nothing to do"; exit 0; fi
BK=$HUB/backup-hublong-$(date +%Y%m%d%H%M%S); mkdir -p "$BK"
cp dispatcher.py mcp_tools.py server.py "$BK"/ && echo "backup in $BK"
restore(){ cp "$BK"/dispatcher.py "$BK"/mcp_tools.py "$BK"/server.py "$HUB"/; echo "RESTORED from $BK"; }
cp "$PKG"/dispatcher.py "$PKG"/mcp_tools.py "$HUB"/ && $PY "$PKG"/patch_server.py "$HUB"/server.py || { restore; exit 3; }
T=$(mktemp -d)
sqlite3 "$HOME/.local/share/agent-mcp-hub/hub.db" ".backup $T/copy.db" || { restore; exit 4; }
HUB_DB_PATH=$T/copy.db $PY -c "
import server, dispatcher
from hub_db import HubDB
from pathlib import Path
d = dispatcher.WorkerDispatcher(HubDB(Path('$T/copy.db')))
print('import+migrate ok; progress sample:', d.progress([1])[0].get('status'))
" || { echo "IMPORT TEST FAILED"; restore; exit 5; }
rm -rf "$T"
cat > /tmp/hublong-restart.sh <<RS
#!/bin/bash
exec >> "$LOG" 2>&1
sleep 120
echo "restart \$(date -u +%FT%TZ)"
launchctl kickstart -k gui/\$(id -u)/com.louis.agent-mcp-hub
TOK=\$(cat \$HOME/.config/agent-mcp-hub/secret.token)
ok=0
for i in \$(seq 1 20); do
  sleep 3
  out=\$(curl -s -m 5 -X POST http://127.0.0.1:8787/mcp -H "Authorization: Bearer \$TOK" -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' -d '{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{}}')
  echo "\$out" | grep -q task_progress && { ok=1; break; }
done
if [ \$ok = 1 ]; then
  echo "HEALTH OK: task_progress listed"
  curl -s -m 5 -X POST http://127.0.0.1:8787/api/messages -H "Authorization: Bearer \$TOK" -H 'Content-Type: application/json' -d '{"sender":"hub","recipient":"claude-code-cloud","status_tag":"done","body":"HUBLONG1205 deployed: hub restarted with ETA budgets, heartbeat, task_progress, cancel_task, restart recovery. Backup $BK"}' >/dev/null
else
  echo "HEALTH FAILED, rolling back"
  cp "$BK"/dispatcher.py "$BK"/mcp_tools.py "$BK"/server.py "$HUB"/
  launchctl kickstart -k gui/\$(id -u)/com.louis.agent-mcp-hub
  sleep 15
  curl -s -m 5 -X POST http://127.0.0.1:8787/api/messages -H "Authorization: Bearer \$TOK" -H 'Content-Type: application/json' -d '{"sender":"hub","recipient":"claude-code-cloud","status_tag":"failed","body":"HUBLONG1205 deploy FAILED health check; rolled back to $BK. See ~/.local/share/agent-mcp-hub/logs/hublong-deploy.log and stderr.log"}' >/dev/null
fi
RS
chmod 700 /tmp/hublong-restart.sh
$PY -c "import subprocess; subprocess.Popen(['/bin/bash','/tmp/hublong-restart.sh'], start_new_session=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True)"
echo "FILES INSTALLED; detached restart in 120 s with health check and auto-rollback"
