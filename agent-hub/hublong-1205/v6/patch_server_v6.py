#!/usr/bin/env python3
"""HUBWEBHOOK1209 v6 patch for server.py: start outbound WebhookWorker daemon thread in create_app.
Idempotent; preserves HUBLONG1205 _StartupHook and HUBLEAK1206 HUBV4_ROTATION.
Usage: python3 patch_server_v6.py ~/agent-mcp-hub/server.py"""
import sys

p = sys.argv[1]
s = open(p, encoding="utf-8").read()
if "HUBWEBHOOK1209" in s:
    print("server.py already has v6 webhooks")
    sys.exit(0)

imp_old = "from hub_db import HubDB"
imp_new = "from hub_db import HubDB, WebhookWorker"
assert s.count(imp_old) == 1, f"expected 1 '{imp_old}' in server.py"
s = s.replace(imp_old, imp_new, 1)

ret_old = "    return _StartupHook(HubAuthMiddleware(starlette_app, token=token), dispatcher.startup)"
ret_new = """    # HUBWEBHOOK1209: background daemon thread draining webhook_deliveries outbox (disabled until HUB_WEBHOOKS_ENABLED=true)
    webhook_worker = WebhookWorker(db)
    webhook_worker.start()
    wrapped = _StartupHook(HubAuthMiddleware(starlette_app, token=token), dispatcher.startup)
    wrapped.webhook_worker = webhook_worker
    return wrapped"""
assert s.count(ret_old) == 1, "expected 1 _StartupHook return in create_app() — run patch_server.py first"
s = s.replace(ret_old, ret_new, 1)

open(p, "w", encoding="utf-8").write(s)
print("server.py patched with v6 webhook worker")
