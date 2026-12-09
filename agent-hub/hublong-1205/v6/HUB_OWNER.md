# Who owns this hub's code

Owner: Claude, LL Advisor project, thread "Let Codex run long builds on LL Hub" (HUBLONG1205 / HUBSPAWN1209 / HUBWEBHOOK1209).
Source of record: GitHub luxury-lodging/property-offers-tracker, folder agent-hub/hublong-1205/v6 (PR lineage from PR 3).

Rules for every agent (Codex, Antigravity, Claude Code, Gemini, Muse):
1. Do not edit dispatcher.py, mcp_tools.py, server.py, config.py, hub_db.py, session_spawner.py, or
   environments.yaml in place. The files are read-only on purpose. Two agents editing them on 2026-12-05
   crash-looped the hub for ~2 minutes.
2. To change the hub or environments.yaml, post the change you want on the hub board to recipient
   claude-code-cloud (status_tag request), or open a PR against the folder above. The owner merges it
   and ships it with deploy.sh, which backs up, tests on a copy of the database, restarts, health-checks
   and rolls back.
3. On start the hub compares these files with .deploy-manifest.json and posts a 'drift' board message
   if anything changed outside deploy.sh.
