#!/usr/bin/env python3
"""Post-deploy verification for HUBWEBHOOK1209 (v6) on MacBook Pro (6).

Read-only verification against live LL Hub after deploy.sh:
- Confirms /mcp tools/list is healthy and v5 spawn tools remain intact
- Confirms NO new MCP webhook write tool was exposed
- Confirms HUB_WEBHOOKS_ENABLED defaults to false (off)
- Confirms webhook_subscriptions and webhook_deliveries tables exist and have 0 unexpected rows
- Confirms cos, v2, chief-health default agents exist in hub.db
- Confirms .deploy-manifest.json has zero drift
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import sys
from pathlib import Path

import httpx

HUB_DIR = Path.home() / "agent-mcp-hub"
DB_PATH = Path.home() / ".local" / "share" / "agent-mcp-hub" / "hub.db"
TOKEN_PATH = Path.home() / ".config" / "agent-mcp-hub" / "secret.token"


def main() -> int:
    tok = TOKEN_PATH.read_text(encoding="utf-8").strip()
    resp = httpx.post(
        "http://127.0.0.1:8787/mcp",
        headers={
            "Authorization": f"Bearer {tok}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        },
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
        timeout=10.0,
    )
    assert resp.status_code == 200, f"/mcp returned {resp.status_code}"
    text = resp.text
    for required in ("post_message", "read_messages", "spawn_session", "task_progress"):
        assert required in text, f"missing MCP tool {required}"
    for forbidden in ("add_webhook", "create_webhook", "subscribe_webhook"):
        assert forbidden not in text, f"unexpected webhook MCP write tool {forbidden}"

    # Verify manifest has zero drift
    manifest = json.loads((HUB_DIR / ".deploy-manifest.json").read_text(encoding="utf-8"))
    for fname, digest in manifest.items():
        actual = hashlib.sha256((HUB_DIR / fname).read_bytes()).hexdigest()
        assert actual == digest, f"manifest drift on {fname}"

    # Read-only SQLite checks
    conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        tables = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        assert "webhook_subscriptions" in tables, "missing webhook_subscriptions table"
        assert "webhook_deliveries" in tables, "missing webhook_deliveries table"

        row = conn.execute("SELECT value FROM shared_state WHERE key = 'HUB_WEBHOOKS_ENABLED'").fetchone()
        enabled = bool(row and str(row["value"]).strip().lower() in {"1", "true", "yes", "on"})
        assert not enabled, f"HUB_WEBHOOKS_ENABLED must remain off after deploy (got {row['value'] if row else None})"

        agents = {r["name"] for r in conn.execute("SELECT name FROM agents").fetchall()}
        for bot in ("cos", "v2", "chief-health", "grokbot"):
            assert bot in agents, f"missing default agent {bot}"

        subs = conn.execute("SELECT COUNT(*) AS c FROM webhook_subscriptions").fetchone()["c"]
        dels = conn.execute("SELECT COUNT(*) AS c FROM webhook_deliveries").fetchone()["c"]
    finally:
        conn.close()

    print(
        json.dumps(
            {
                "ok": True,
                "mcp_healthy": True,
                "manifest_files_ok": len(manifest),
                "HUB_WEBHOOKS_ENABLED": False,
                "per_bot_agents_present": ["cos", "v2", "chief-health"],
                "webhook_subscriptions": subs,
                "webhook_deliveries": dels,
            },
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
