"""Offline release tests. No launchd calls, live database, or network."""
import atexit
import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

# Bind module-level defaults to a scratch directory before any hub imports.
_import_root = tempfile.TemporaryDirectory()
atexit.register(_import_root.cleanup)
for _key, _suffix in {"HUB_CONFIG_DIR": "config", "HUB_DATA_DIR": "data",
                      "HUB_DB_PATH": "hub.db", "HUB_TOKEN_PATH": "secret.token",
                      "HUB_WEBHOOK_SECRETS_PATH": "webhooks.json"}.items():
    os.environ[_key] = str(Path(_import_root.name) / _suffix)
os.environ.pop("HUB_AUTH_TOKEN", None)

import config
import deploy as d
from hub_db import HubDB, validate_webhook_url


class PolicyTests(unittest.TestCase):
    def test_exact_destination(self):
        self.assertEqual(validate_webhook_url(d.URL), d.URL)
        for host in ["other.supabase.co", "sub." + config.HUB_WEBHOOK_EXACT_HOST,
                     config.HUB_WEBHOOK_EXACT_HOST + ".example.org"]:
            with self.subTest(host=host), self.assertRaises(ValueError):
                validate_webhook_url("https://" + host + "/")
        for host in ["cursor.sh", "webhooks.grok.com"]:
            self.assertTrue(validate_webhook_url("https://" + host))
        with self.assertRaises(ValueError):
            validate_webhook_url(d.URL.replace("https:", "http:"))


class DeploymentTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.hub = self.root / "hub"
        self.hub.mkdir()
        self.source = d.HUB
        for name in (*d.BASE, d.MANIFEST):
            shutil.copy2(self.source / name, self.hub / name)
        manifest = json.loads((self.hub / d.MANIFEST).read_bytes())
        for name in manifest.keys() - d.BASE.keys():
            shutil.copy2(self.source / name, self.hub / name)
        self.original = {name: (self.hub / name).read_bytes() for name in (*d.BASE, d.MANIFEST)}
        self.secrets = self.root / "webhooks.json"
        self.token = self.root / "secret.token"
        self.token.write_text(os.urandom(32).hex())
        self.secrets.write_text(json.dumps({"another": {"keep": True}}))
        self.env = dict(HUB_CONFIG_DIR=str(self.root), HUB_DATA_DIR=str(self.root),
                        HUB_TOKEN_PATH=str(self.token), HUB_DB_PATH=str(self.root / "hub.db"),
                        HUB_WEBHOOK_SECRETS_PATH=str(self.secrets), HUB_AUTH_TOKEN="")
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(patch.dict(os.environ, self.env))
        def replace(obj, key, value):
            self.stack.enter_context(patch.object(obj, key, value))
        replace(d, "HUB", self.hub)
        for key, value in [("DB_PATH", self.root / "hub.db"), ("CONFIG_DIR", self.root),
                           ("DATA_DIR", self.root), ("LOG_DIR", self.root / "logs"),
                           ("TOKEN_PATH", self.token), ("HUB_WEBHOOK_SECRETS_PATH", self.secrets)]:
            replace(config, key, value)
        self.cli_path = self.hub / "pkg-v7" / "manage_webhooks.py"
        self.cli_path.parent.mkdir()
        shutil.copy2(d.CLI, self.cli_path)
        # Owner CLI imports these modules via its own script directory in this fixture.
        for name in d.BASE:
            (self.cli_path.parent / name).symlink_to(self.hub / name)
        replace(d, "CLI", self.cli_path)
        self.db = HubDB(self.root / "hub.db")
        replace(d, "HubDB", lambda: self.db)
        self.assertEqual(self.db.db_path.parent, self.root)
        self.db.set_shared_state("HUB_WEBHOOKS_ENABLED", "true")
        self.restart_count = 0
        def restart():
            self.restart_count += 1
        replace(d, "restart", restart)
        replace(d, "health", lambda token: None)
        replace(d, "request", self.post)
        self.code = 200
        self.posts = 0
        run = d.subprocess.run
        def checked_run(args, **kw):
            if str(d.PKG / "test_v9.py") not in args:
                return run(args, **kw)
        replace(d.subprocess, "run", checked_run)

    def post(self, path, token, data):
        self.assertEqual(path, "/api/messages")
        self.assertTrue(token == self.token.read_text())
        self.assertEqual(data, d.MESSAGE)
        self.posts += 1
        msg = self.db.post_message(**data)
        with self.db._conn() as con:
            con.execute("UPDATE webhook_deliveries SET status=?,last_http_status=? WHERE message_id=?",
                        ("sent" if self.code == 200 else "failed", self.code, msg["id"]))
        return msg

    def test_two_deployments_one_message(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            d.deploy()
            d.deploy()
        self.assertEqual(self.posts, 1)
        self.assertNotIn(self.token.read_text(), output.getvalue())
        self.assertIn("sent 200", output.getvalue())
        entries = json.loads(self.secrets.read_text())
        self.assertTrue(entries[d.NAME]["hmac_secret"] == self.token.read_text())
        self.assertEqual(entries[d.NAME]["auth_header"], "X-LL-Hub-Client: claude-code-cloud")
        self.assertTrue(entries["another"]["keep"])
        self.assertEqual(self.secrets.stat().st_mode & 0o777, 0o600)
        sub = self.db.get_webhook_subscription(d.NAME)
        self.assertEqual((sub["debounce_s_urgent"], sub["debounce_s_other"], sub["max_per_hour"]),
                         (30, 120, 30))
        self.assertEqual(sub["url"], d.URL)
        for name in (*d.BASE, d.MANIFEST):
            self.assertEqual((self.hub / name).stat().st_mode & 0o222, 0)
        d.verify()

    def test_failed_delivery_restores_prior_state(self):
        prior = self.db.upsert_webhook_subscription(name=d.NAME, url="https://grok.com/old",
                                                     secret_ref="old", enabled=False)
        self.code = 401
        with self.assertRaisesRegex(RuntimeError, "tagged delivery"):
            d.deploy()
        self.assertEqual(self.restart_count, 2)
        self.assertEqual(json.loads(self.secrets.read_text()), {"another": {"keep": True}})
        self.assertEqual(self.db.get_webhook_subscription(d.NAME), prior)
        for name, original in self.original.items():
            self.assertEqual((self.hub / name).read_bytes(), original)

    def test_drift_prevents_restart(self):
        d.atomic(self.hub / "config.py", b"changed", 0o444)
        with self.assertRaisesRegex(RuntimeError, "drift"):
            d.deploy()
        self.assertEqual(self.restart_count, 0)


if __name__ == "__main__":
    unittest.main()
