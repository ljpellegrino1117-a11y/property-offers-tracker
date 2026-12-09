#!/usr/bin/env python3
"""Owner CLI for managing LL Hub outbound webhook subscriptions (HUBWEBHOOK1209).

Subscriptions are intentionally NOT exposed via MCP write tools so remote bots
cannot add exfiltration targets. Secrets live ONLY in ~/.config/agent-mcp-hub/webhooks.json
(chmod 600), never in SQLite.

Usage examples:
  ~/agent-mcp-hub/.venv/bin/python manage_webhooks.py status
  ~/agent-mcp-hub/.venv/bin/python manage_webhooks.py init-secrets-example
  ~/agent-mcp-hub/.venv/bin/python manage_webhooks.py add \
      --name cos --url https://webhooks.grok.com/trigger/... --secret-ref cos \
      --recipients cos --mention-terms cos --exclude-senders hub,cos
  ~/agent-mcp-hub/.venv/bin/python manage_webhooks.py list
  ~/agent-mcp-hub/.venv/bin/python manage_webhooks.py enable cos
  ~/agent-mcp-hub/.venv/bin/python manage_webhooks.py disable cos
  ~/agent-mcp-hub/.venv/bin/python manage_webhooks.py deliveries --limit 20
"""

from __future__ import annotations

import argparse
import json
import stat
import sys
from pathlib import Path

HUB_DIR = Path.home() / "agent-mcp-hub"
if str(HUB_DIR) not in sys.path:
    sys.path.append(str(HUB_DIR))

import config  # noqa: E402
from hub_db import DEFAULT_EXCLUDE_TAGS, DEFAULT_URGENT_TAGS, HubDB  # noqa: E402


def _split_csv(val: str | None) -> list[str] | None:
    if val is None:
        return None
    return [x.strip() for x in val.split(",") if x.strip()]


def cmd_status(db: HubDB, _args: argparse.Namespace) -> int:
    enabled = db.is_webhooks_enabled()
    subs = db.list_webhook_subscriptions()
    sec_path = config.HUB_WEBHOOK_SECRETS_PATH
    sec_exists = sec_path.exists()
    sec_mode = oct(stat.S_IMODE(sec_path.stat().st_mode)) if sec_exists else None
    sec_keys: list[str] = []
    if sec_exists:
        try:
            raw = json.loads(sec_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                sec_keys = sorted(raw.keys())
        except Exception:
            sec_keys = ["<parse-error>"]
    with db._conn() as conn:
        counts = {
            r["status"]: int(r["cnt"])
            for r in conn.execute(
                "SELECT status, COUNT(*) AS cnt FROM webhook_deliveries GROUP BY status"
            ).fetchall()
        }
    out = {
        "HUB_WEBHOOKS_ENABLED": enabled,
        "db_path": str(db.db_path),
        "allowed_hosts": list(config.HUB_WEBHOOK_ALLOWED_HOSTS),
        "subscriptions_total": len(subs),
        "subscriptions_enabled": sum(1 for s in subs if s["enabled"]),
        "deliveries_by_status": counts,
        "secrets_file": {
            "path": str(sec_path),
            "exists": sec_exists,
            "mode": sec_mode,
            "secret_refs": sec_keys,
        },
    }
    print(json.dumps(out, indent=2))
    return 0


def cmd_add(db: HubDB, args: argparse.Namespace) -> int:
    sub = db.upsert_webhook_subscription(
        name=args.name,
        url=args.url,
        secret_ref=args.secret_ref,
        recipients=_split_csv(args.recipients),
        mention_terms=_split_csv(args.mention_terms),
        channels=_split_csv(args.channels),
        urgent_tags=_split_csv(args.urgent_tags) if args.urgent_tags else list(DEFAULT_URGENT_TAGS),
        exclude_senders=_split_csv(args.exclude_senders),
        exclude_tags=_split_csv(args.exclude_tags) if args.exclude_tags else list(DEFAULT_EXCLUDE_TAGS),
        debounce_s_urgent=args.debounce_urgent,
        debounce_s_other=args.debounce_other,
        max_per_hour=args.max_per_hour,
        enabled=not args.disabled,
    )
    print(json.dumps(sub, indent=2))
    return 0


def cmd_list(db: HubDB, _args: argparse.Namespace) -> int:
    print(json.dumps(db.list_webhook_subscriptions(), indent=2))
    return 0


def cmd_toggle(db: HubDB, args: argparse.Namespace, enabled: bool) -> int:
    sub = db.set_webhook_subscription_enabled(args.name, enabled=enabled)
    if not sub:
        print(f"Subscription '{args.name}' not found", file=sys.stderr)
        return 1
    print(json.dumps(sub, indent=2))
    return 0


def cmd_remove(db: HubDB, args: argparse.Namespace) -> int:
    ok = db.delete_webhook_subscription(args.name)
    if not ok:
        print(f"Subscription '{args.name}' not found", file=sys.stderr)
        return 1
    print(json.dumps({"deleted": args.name}))
    return 0


def cmd_deliveries(db: HubDB, args: argparse.Namespace) -> int:
    sub_id = None
    if args.sub:
        sub = db.get_webhook_subscription(args.sub)
        if not sub:
            print(f"Subscription '{args.sub}' not found", file=sys.stderr)
            return 1
        sub_id = int(sub["id"])
    rows = db.list_webhook_deliveries(sub_id=sub_id, status=args.status, limit=args.limit)
    print(json.dumps(rows, indent=2))
    return 0


def cmd_init_secrets_example(_db: HubDB, _args: argparse.Namespace) -> int:
    example = {
        "cos": {
            "auth_header": "Authorization: Bearer <paste-cos-trigger-key>",
            "hmac_secret": None,
        },
        "v2": {
            "auth_header": "Authorization: Bearer <paste-v2-trigger-key>",
            "hmac_secret": None,
        },
        "chief-health": {
            "auth_header": "Authorization: Bearer <paste-chief-health-trigger-key>",
            "hmac_secret": None,
        },
    }
    print(f"# Save to {config.HUB_WEBHOOK_SECRETS_PATH} and run: chmod 600 {config.HUB_WEBHOOK_SECRETS_PATH}")
    print(json.dumps(example, indent=2))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Manage LL Hub outbound webhook subscriptions")
    parser.add_argument("--db", default=None, help="Optional path to hub.db (defaults to HUB_DB_PATH)")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("status", help="Show kill switch, subscription summary, and secrets file status")
    sub.add_parser("list", help="List webhook subscriptions (no secrets)")
    sub.add_parser("init-secrets-example", help="Print webhooks.json template for ~/.config/agent-mcp-hub/webhooks.json")

    p_add = sub.add_parser("add", help="Add or update a webhook subscription")
    p_add.add_argument("--name", required=True, help="Unique subscription name (e.g. cos, v2, chief-health)")
    p_add.add_argument("--url", required=True, help="HTTPS webhook trigger URL (cursor.sh or grok.com)")
    p_add.add_argument("--secret-ref", required=True, help="Key name in ~/.config/agent-mcp-hub/webhooks.json")
    p_add.add_argument("--recipients", default=None, help="Comma-separated recipients (defaults to subscription name)")
    p_add.add_argument("--mention-terms", default=None, help="Comma-separated mention terms (defaults to subscription name)")
    p_add.add_argument("--channels", default=None, help="Optional comma-separated channel allowlist (omit for all)")
    p_add.add_argument("--urgent-tags", default=None, help="Comma-separated urgent tags")
    p_add.add_argument("--exclude-senders", default=None, help="Comma-separated excluded senders (defaults to hub,<name>)")
    p_add.add_argument("--exclude-tags", default=None, help="Comma-separated excluded status tags")
    p_add.add_argument("--debounce-urgent", type=int, default=30, help="Debounce seconds for urgent tags (default 30)")
    p_add.add_argument("--debounce-other", type=int, default=600, help="Debounce seconds for non-urgent tags (default 600)")
    p_add.add_argument("--max-per-hour", type=int, default=60, help="Circuit breaker max POST batches/hour (default 60)")
    p_add.add_argument("--disabled", action="store_true", help="Create subscription in disabled state")

    p_en = sub.add_parser("enable", help="Enable a subscription (resets auth failure counter)")
    p_en.add_argument("name")

    p_dis = sub.add_parser("disable", help="Disable a subscription")
    p_dis.add_argument("name")

    p_rm = sub.add_parser("remove", help="Delete a subscription")
    p_rm.add_argument("name")

    p_del = sub.add_parser("deliveries", help="Inspect recent webhook_deliveries rows")
    p_del.add_argument("--sub", default=None, help="Filter by subscription name")
    p_del.add_argument("--status", default=None, help="Filter by status (pending|sending|sent|failed|dropped)")
    p_del.add_argument("--limit", type=int, default=20)

    args = parser.parse_args()
    db = HubDB(Path(args.db)) if args.db else HubDB()

    if args.cmd == "status":
        return cmd_status(db, args)
    if args.cmd == "list":
        return cmd_list(db, args)
    if args.cmd == "init-secrets-example":
        return cmd_init_secrets_example(db, args)
    if args.cmd == "add":
        return cmd_add(db, args)
    if args.cmd == "enable":
        return cmd_toggle(db, args, True)
    if args.cmd == "disable":
        return cmd_toggle(db, args, False)
    if args.cmd == "remove":
        return cmd_remove(db, args)
    if args.cmd == "deliveries":
        return cmd_deliveries(db, args)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
