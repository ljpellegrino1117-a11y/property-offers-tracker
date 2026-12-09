#!/bin/bash
# Rollback LL Hub from the latest (or specified) backup-hublong-* directory on MacBook Pro (6).
# Usage: cd ~/hublong-pkg-6 && bash ./rollback.sh [backup_dir]
set -u
HUB=$HOME/agent-mcp-hub
LOG=$HOME/.local/share/agent-mcp-hub/logs/hublong-deploy.log
OLD_FILES="dispatcher.py mcp_tools.py server.py config.py hub_db.py"
NEW_FILES="session_spawner.py environments.yaml"
ALL_FILES="$OLD_FILES $NEW_FILES"

say(){ echo "$*" | tee -a "$LOG"; }
[ "$(scutil --get ComputerName)" = "MacBook Pro (6)" ] || { say "WRONG MAC, abort"; exit 2; }

BK="${1:-$(ls -dt "$HUB"/backup-hublong-* 2>/dev/null | head -n 1)}"
[ -n "$BK" ] && [ -d "$BK" ] || { say "No backup directory found in $HUB"; exit 2; }

say "=== rollback $(date -u +%FT%TZ) from $BK ==="
cd "$HUB" || exit 2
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
for f in $NEW_FILES; do
  [ -f "$HUB/$f" ] && chmod a-w "$HUB/$f"
done

launchctl kickstart -k "gui/$(id -u)/com.louis.agent-mcp-hub" || { say "kickstart failed"; exit 3; }
TOK=$(cat "$HOME/.config/agent-mcp-hub/secret.token")
for i in $(seq 1 15); do
  sleep 2
  if curl -s -m 5 -X POST http://127.0.0.1:8787/mcp \
      -H "Authorization: Bearer $TOK" \
      -H 'Content-Type: application/json' \
      -H 'Accept: application/json, text/event-stream' \
      -d '{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{}}' | grep -q task_progress; then
    say "ROLLBACK HEALTH OK from $BK"
    exit 0
  fi
done
say "ROLLBACK HEALTH CHECK TIMED OUT"
exit 4
