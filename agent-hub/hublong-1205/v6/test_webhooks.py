#!/usr/bin/env python3
"""Unit & integration test suite for HUBWEBHOOK1209 (outbound webhooks on LL Hub).

Covers all 8 test scenarios from the HUBWEBHOOK1209 spec plus per-bot isolation
(cos, v2, chief-health), HMAC signing, 4 KB payload cap, URL allowlist, and pruning.
"""

from __future__ import annotations

import hashlib
import hmac
import http.server
import json
import logging
import os
import socket
import socketserver
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any

# Isolate config/data dirs before importing config/hub_db so unit tests never touch live ~/.config or ~/.local
import atexit
import shutil

_TEST_BASE_DIR = tempfile.mkdtemp(prefix="hubwebhook-test-")
atexit.register(shutil.rmtree, _TEST_BASE_DIR, True)
os.environ["HUB_CONFIG_DIR"] = str(Path(_TEST_BASE_DIR) / "config")
os.environ["HUB_DATA_DIR"] = str(Path(_TEST_BASE_DIR) / "data")

# Allow PYTHONPATH (e.g. deploy.sh testing installed $HUB) to take precedence, falling back to package dir
PKG_DIR = Path(__file__).resolve().parent
if str(PKG_DIR) not in sys.path:
    sys.path.append(str(PKG_DIR))

import config  # noqa: E402
from hub_db import (  # noqa: E402
    HubDB,
    WebhookWorker,
    parse_retry_after,
    scrub_webhook_error,
    utc_from_epoch,
    validate_webhook_url,
)


class _MockWebhookReceiver:
    """Thread-safe local HTTP server recording requests and replaying scripted responses."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.requests: list[dict[str, Any]] = []
        self.responses: list[tuple[int, dict[str, str], str]] = []
        self.default_response: tuple[int, dict[str, str], str] = (200, {}, '{"ok":true}')
        self.delay_sec: float = 0.0
        receiver = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                pass

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length) if length > 0 else b""
                hdrs = {k.lower(): v for k, v in self.headers.items()}
                try:
                    parsed = json.loads(raw.decode("utf-8"))
                except Exception:
                    parsed = None
                with receiver.lock:
                    delay = receiver.delay_sec
                    receiver.requests.append(
                        {
                            "path": self.path,
                            "headers": hdrs,
                            "raw_body": raw,
                            "json": parsed,
                            "received_at": time.time(),
                        }
                    )
                    if receiver.responses:
                        status, resp_hdrs, resp_body = receiver.responses.pop(0)
                    else:
                        status, resp_hdrs, resp_body = receiver.default_response
                if delay > 0:
                    time.sleep(delay)
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                for k, v in resp_hdrs.items():
                    self.send_header(k, v)
                body_bytes = resp_body.encode("utf-8")
                self.send_header("Content-Length", str(len(body_bytes)))
                self.end_headers()
                self.wfile.write(body_bytes)

        class ReuseTCPServer(socketserver.ThreadingTCPServer):
            allow_reuse_address = True

        self._server = ReuseTCPServer(("127.0.0.1", 0), Handler)
        self.port = int(self._server.server_address[1])
        self.url = f"http://127.0.0.1:{self.port}/webhook"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def set_responses(self, responses: list[tuple[int, dict[str, str], str]]) -> None:
        with self.lock:
            self.responses = list(responses)

    def clear_requests(self) -> None:
        with self.lock:
            self.requests.clear()

    def snapshot_requests(self) -> list[dict[str, Any]]:
        with self.lock:
            return list(self.requests)

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


class _LogCaptureHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append(self.format(record))


class HubWebhookTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.tmp = Path(self.tmpdir.name)
        self.db_path = self.tmp / "hub.db"
        self.secrets_path = self.tmp / "webhooks.json"
        self.db = HubDB(self.db_path)
        self.receiver = _MockWebhookReceiver()
        self._write_secrets(
            {
                "grok-key": {"auth_header": "Authorization: Bearer test-bearer-token-12345", "hmac_secret": None},
                "cos-key": {"auth_header": "Authorization: Bearer cos-secret-token-abcde", "hmac_secret": "hmac-cos-secret"},
                "v2-key": {"auth_header": "Authorization: Bearer v2-secret-token-fghij", "hmac_secret": None},
                "health-key": {"auth_header": "Authorization: Bearer health-secret-token-klmno", "hmac_secret": None},
            }
        )

    def tearDown(self) -> None:
        self.receiver.close()
        self.tmpdir.cleanup()

    def _write_secrets(self, data: dict[str, Any]) -> None:
        self.secrets_path.write_text(json.dumps(data), encoding="utf-8")
        os.chmod(self.secrets_path, 0o600)

    def _make_worker(self, **kwargs: Any) -> WebhookWorker:
        defaults: dict[str, Any] = {
            "secrets_path": self.secrets_path,
            "poll_sec": 0.05,
            "timeout_sec": 2.0,
            "allowed_hosts": ("127.0.0.1", "localhost"),
            "allow_http": True,
            "backoff_seconds": (0.05, 0.05, 0.05, 0.05, 0.05),
            "max_attempts": 5,
        }
        defaults.update(kwargs)
        return WebhookWorker(self.db, **defaults)

    def _add_local_sub(self, name: str = "grok-main", **kwargs: Any) -> dict[str, Any]:
        defaults: dict[str, Any] = {
            "url": self.receiver.url,
            "secret_ref": "grok-key",
            "recipients": ["grokbot", "all"],
            "mention_terms": ["grokbot"],
            "exclude_senders": ["hub", "grokbot"],
            "debounce_s_urgent": 0,
            "debounce_s_other": 0,
            "max_per_hour": 60,
            "allowed_hosts": ("127.0.0.1", "localhost"),
            "allow_http": True,
        }
        defaults.update(kwargs)
        return self.db.upsert_webhook_subscription(name=name, **defaults)

    # ── Test 7: Kill switch off by default = zero rows ──────────────────────

    def test_07_kill_switch_off_default_zero_rows_and_zero_posts(self) -> None:
        self.assertFalse(self.db.is_webhooks_enabled())
        self._add_local_sub()

        self.db.post_message(sender="muse", recipient="grokbot", status_tag="request", body="ping while off")
        self.assertEqual(len(self.db.list_webhook_deliveries()), 0)

        self.db.set_shared_state("HUB_WEBHOOKS_ENABLED", "false", updated_by="test")
        self.db.post_message(sender="muse", recipient="grokbot", status_tag="request", body="ping while explicit false")
        self.assertEqual(len(self.db.list_webhook_deliveries()), 0)

        # Even if a pending row exists when kill switch flips off, worker sends zero HTTP requests
        self.db.set_shared_state("HUB_WEBHOOKS_ENABLED", "true", updated_by="test")
        self.db.post_message(sender="muse", recipient="grokbot", status_tag="request", body="enqueued while on")
        self.assertEqual(len(self.db.list_webhook_deliveries()), 1)

        self.db.set_shared_state("HUB_WEBHOOKS_ENABLED", "false", updated_by="test")
        worker = self._make_worker()
        self.assertEqual(worker.run_once(), 0)
        self.assertEqual(len(self.receiver.snapshot_requests()), 0)

    # ── Test 1: Match matrix + per-bot recipient isolation ──────────────────

    def test_01_match_matrix(self) -> None:
        self.db.set_shared_state("HUB_WEBHOOKS_ENABLED", "true", updated_by="test")
        sub = self._add_local_sub(
            name="grok-sub",
            recipients=["grokbot", "all"],
            mention_terms=["grokbot"],
            channels=["general"],
            exclude_senders=["hub", "grokbot"],
            exclude_tags=["started", "HUBSPAWN"],
        )

        # Should match:
        m_exact = self.db.post_message(sender="muse", recipient="grokbot", status_tag="info", body="direct msg")
        m_all_mention = self.db.post_message(sender="muse", recipient="all", status_tag="info", body="hey grokbot review this")
        m_at_mention = self.db.post_message(sender="muse", recipient="codex", status_tag="info", body="cc @grokbot please see")

        # Should NOT match:
        self.db.post_message(sender="muse", recipient="all", status_tag="info", body="broadcast without mention")
        self.db.post_message(sender="muse", recipient="codex", status_tag="info", body="mentions grokbot without at-sign")
        self.db.post_message(sender="muse", recipient="codex", status_tag="info", body="email test@grokbot.com should not match")
        self.db.post_message(sender="grokbot", recipient="grokbot", status_tag="request", body="own sender loop")
        self.db.post_message(sender="hub", recipient="grokbot", status_tag="request", body="hub system message")
        self.db.post_message(sender="muse", recipient="grokbot", status_tag="started", body="Started Task #1")
        self.db.post_message(sender="muse", recipient="grokbot", status_tag="HUBSPAWN", body="[HUBSPAWN] event=spawned")
        self.db.post_message(sender="muse", recipient="grokbot", channel="facts", status_tag="info", body="wrong channel")

        deliveries = self.db.list_webhook_deliveries(sub_id=sub["id"])
        matched_ids = sorted(d["message_id"] for d in deliveries)
        self.assertEqual(matched_ids, sorted([m_exact["id"], m_all_mention["id"], m_at_mention["id"]]))

    def test_01b_per_bot_recipient_isolation(self) -> None:
        # Verify cos, v2, chief-health are seeded in DEFAULT_AGENTS
        agent_names = {a["name"] for a in self.db.list_agents()}
        self.assertTrue({"cos", "v2", "chief-health", "grokbot"}.issubset(agent_names))

        self.db.set_shared_state("HUB_WEBHOOKS_ENABLED", "true", updated_by="test")
        sub_cos = self._add_local_sub(
            name="cos",
            secret_ref="cos-key",
            recipients=["cos"],
            mention_terms=["cos"],
            exclude_senders=["hub", "cos"],
        )
        sub_v2 = self._add_local_sub(
            name="v2",
            secret_ref="v2-key",
            recipients=["v2"],
            mention_terms=["v2"],
            exclude_senders=["hub", "v2"],
        )
        sub_health = self._add_local_sub(
            name="chief-health",
            secret_ref="health-key",
            recipients=["chief-health"],
            mention_terms=["chief-health"],
            exclude_senders=["hub", "chief-health"],
        )

        # Shared "grokbot" name wakes NONE of the per-bot subscriptions
        self.db.post_message(sender="muse", recipient="grokbot", status_tag="request", body="legacy grokbot msg")
        self.assertEqual(len(self.db.list_webhook_deliveries()), 0)

        # Direct to cos wakes ONLY cos
        m_cos = self.db.post_message(sender="muse", recipient="cos", status_tag="request", body="for cos")
        # Mention of chief-health on recipient=all wakes ONLY chief-health
        m_health = self.db.post_message(sender="muse", recipient="all", status_tag="info", body="chief-health check vitals")
        # @v2 on other recipient wakes ONLY v2
        m_v2 = self.db.post_message(sender="muse", recipient="codex", status_tag="info", body="looping in @v2")
        # Self-post from cos does not wake cos
        self.db.post_message(sender="cos", recipient="cos", status_tag="request", body="self note")

        self.assertEqual([d["message_id"] for d in self.db.list_webhook_deliveries(sub_id=sub_cos["id"])], [m_cos["id"]])
        self.assertEqual([d["message_id"] for d in self.db.list_webhook_deliveries(sub_id=sub_v2["id"])], [m_v2["id"]])
        self.assertEqual([d["message_id"] for d in self.db.list_webhook_deliveries(sub_id=sub_health["id"])], [m_health["id"]])

    # ── Test 2: post_message latency unchanged with receiver down ───────────

    def test_02_post_message_latency_unchanged_when_receiver_down(self) -> None:
        # Allocate and immediately close a local port so any TCP connect fails/refuses
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("127.0.0.1", 0))
        dead_port = sock.getsockname()[1]
        sock.close()

        self.db.set_shared_state("HUB_WEBHOOKS_ENABLED", "true", updated_by="test")
        self._add_local_sub(name="dead-sub", url=f"http://127.0.0.1:{dead_port}/down")

        t0 = time.perf_counter()
        for i in range(25):
            self.db.post_message(sender="muse", recipient="grokbot", status_tag="request", body=f"msg {i}")
        elapsed = time.perf_counter() - t0
        avg_ms = (elapsed / 25.0) * 1000.0
        self.assertLess(avg_ms, 50.0, f"post_message too slow ({avg_ms:.2f} ms avg) — should never touch network")
        self.assertEqual(len(self.db.list_webhook_deliveries(status="pending")), 25)

    # ── Test 3: 500,500,200 retry; 401 fail-fast & 3x disable; 429 Retry-After

    def test_03a_retry_500_500_200_then_sent(self) -> None:
        self.db.set_shared_state("HUB_WEBHOOKS_ENABLED", "true", updated_by="test")
        sub = self._add_local_sub()
        self.receiver.set_responses(
            [
                (500, {}, "err 1"),
                (500, {}, "err 2"),
                (200, {}, '{"ok":true}'),
            ]
        )
        self.db.post_message(sender="muse", recipient="grokbot", status_tag="request", body="retry me")
        worker = self._make_worker(backoff_seconds=(0.05, 0.05, 0.05, 0.05, 0.05))

        worker.run_once()
        d1 = self.db.list_webhook_deliveries(sub_id=sub["id"])[0]
        self.assertEqual(d1["status"], "pending")
        self.assertEqual(d1["attempts"], 1)
        self.assertEqual(d1["last_http_status"], 500)

        time.sleep(0.08)
        worker.run_once()
        d2 = self.db.list_webhook_deliveries(sub_id=sub["id"])[0]
        self.assertEqual(d2["status"], "pending")
        self.assertEqual(d2["attempts"], 2)

        time.sleep(0.08)
        worker.run_once()
        d3 = self.db.list_webhook_deliveries(sub_id=sub["id"])[0]
        self.assertEqual(d3["status"], "sent")
        self.assertEqual(d3["attempts"], 3)
        self.assertEqual(d3["last_http_status"], 200)
        self.assertIsNone(d3["last_error"])
        self.assertIsNotNone(d3["sent_at"])
        self.assertEqual(len(self.receiver.snapshot_requests()), 3)

    def test_03b_retry_exhaustion_marks_failed_after_5_attempts(self) -> None:
        self.db.set_shared_state("HUB_WEBHOOKS_ENABLED", "true", updated_by="test")
        sub = self._add_local_sub()
        self.receiver.default_response = (503, {}, "unavailable")
        self.db.post_message(sender="muse", recipient="grokbot", status_tag="request", body="always 503")
        worker = self._make_worker(backoff_seconds=(0.01, 0.01, 0.01, 0.01, 0.01), max_attempts=5)

        for _ in range(5):
            worker.run_once()
            time.sleep(0.03)

        d = self.db.list_webhook_deliveries(sub_id=sub["id"])[0]
        self.assertEqual(d["status"], "failed")
        self.assertEqual(d["attempts"], 5)
        self.assertEqual(d["last_http_status"], 503)

    def test_03c_401_fail_fast_and_3_straight_disables_sub(self) -> None:
        self.db.set_shared_state("HUB_WEBHOOKS_ENABLED", "true", updated_by="test")
        sub = self._add_local_sub(name="bad-auth-sub")
        self.receiver.default_response = (401, {}, "unauthorized")
        worker = self._make_worker()

        # 1st 401: fail-fast (no retry!)
        self.db.post_message(sender="muse", recipient="grokbot", status_tag="request", body="auth 1")
        worker.run_once()
        d1 = self.db.list_webhook_deliveries(sub_id=sub["id"])[0]
        self.assertEqual(d1["status"], "failed")
        self.assertEqual(d1["attempts"], 1)
        self.assertEqual(d1["last_http_status"], 401)
        self.assertTrue(self.db.get_webhook_subscription("bad-auth-sub")["enabled"])

        # 2nd 401
        self.db.post_message(sender="muse", recipient="grokbot", status_tag="request", body="auth 2")
        worker.run_once()
        self.assertTrue(self.db.get_webhook_subscription("bad-auth-sub")["enabled"])

        # 3rd straight 401 -> disables subscription & posts ONE fact to channel='facts', recipient='hub'
        self.db.post_message(sender="muse", recipient="grokbot", status_tag="request", body="auth 3")
        worker.run_once()
        updated = self.db.get_webhook_subscription("bad-auth-sub")
        self.assertFalse(updated["enabled"])
        self.assertEqual(updated["consecutive_auth_failures"], 3)

        facts = self.db.read_messages(channel="facts", recipient="hub", limit=20)
        auth_facts = [m for m in facts if "bad-auth-sub" in m["body"] and "disabled" in m["body"]]
        self.assertEqual(len(auth_facts), 1)
        self.assertEqual(auth_facts[0]["sender"], "hub")
        self.assertEqual(auth_facts[0]["recipient"], "hub")

    def test_03d_429_honors_retry_after(self) -> None:
        self.db.set_shared_state("HUB_WEBHOOKS_ENABLED", "true", updated_by="test")
        sub = self._add_local_sub()
        self.receiver.set_responses(
            [
                (429, {"Retry-After": "1"}, "rate limited"),
                (200, {}, '{"ok":true}'),
            ]
        )
        self.db.post_message(sender="muse", recipient="grokbot", status_tag="request", body="rate limit test")
        worker = self._make_worker(backoff_seconds=(0.01, 0.01, 0.01, 0.01, 0.01))

        t0 = time.time()
        worker.run_once()
        d = self.db.list_webhook_deliveries(sub_id=sub["id"])[0]
        self.assertEqual(d["status"], "pending")
        self.assertEqual(d["last_http_status"], 429)

        # Should NOT fire immediately at 0.1s because Retry-After is 1s
        time.sleep(0.15)
        self.assertEqual(worker.run_once(), 0)
        self.assertEqual(len(self.receiver.snapshot_requests()), 1)

        # Wait for Retry-After to elapse, then verify delivery succeeds
        wait_left = max(0.0, 1.08 - (time.time() - t0))
        time.sleep(wait_left)
        self.assertEqual(worker.run_once(), 1)
        d_done = self.db.list_webhook_deliveries(sub_id=sub["id"])[0]
        self.assertEqual(d_done["status"], "sent")
        self.assertEqual(len(self.receiver.snapshot_requests()), 2)

        # Verify HTTP-date Retry-After parsing as well
        future_date = time.strftime("%a, %d %b %Y %H:%M:%S GMT", time.gmtime(time.time() + 120))
        parsed = parse_retry_after(future_date)
        self.assertIsNotNone(parsed)
        self.assertGreater(parsed, 100.0)

    # ── Test 4: Crash between enqueue and send, restart, exactly one delivery

    def test_04_crash_between_enqueue_and_send_restart_single_delivery(self) -> None:
        self.db.set_shared_state("HUB_WEBHOOKS_ENABLED", "true", updated_by="test")
        sub = self._add_local_sub()
        msg = self.db.post_message(sender="muse", recipient="grokbot", status_tag="request", body="survive crash")

        # Simulate process restart before worker ever drained (new HubDB + new WebhookWorker)
        db_restarted = HubDB(self.db_path)
        worker_restarted = WebhookWorker(
            db_restarted,
            secrets_path=self.secrets_path,
            poll_sec=0.05,
            timeout_sec=2.0,
            allowed_hosts=("127.0.0.1", "localhost"),
            allow_http=True,
        )
        worker_restarted.start()
        try:
            deadline = time.time() + 2.0
            while time.time() < deadline and len(self.receiver.snapshot_requests()) < 1:
                time.sleep(0.05)
            time.sleep(0.15)
        finally:
            worker_restarted.stop()

        reqs = self.receiver.snapshot_requests()
        self.assertEqual(len(reqs), 1)
        self.assertEqual(reqs[0]["json"]["first_id"], msg["id"])
        self.assertEqual(db_restarted.list_webhook_deliveries(sub_id=sub["id"])[0]["status"], "sent")

        # Also test crash while row was mid-flight (status='sending')
        self.receiver.clear_requests()
        msg2 = db_restarted.post_message(sender="muse", recipient="grokbot", status_tag="request", body="mid-flight crash")
        with db_restarted._conn() as conn:
            conn.execute("UPDATE webhook_deliveries SET status = 'sending' WHERE message_id = ?", (msg2["id"],))
        worker_restarted2 = WebhookWorker(
            HubDB(self.db_path),
            secrets_path=self.secrets_path,
            poll_sec=0.05,
            timeout_sec=2.0,
            allowed_hosts=("127.0.0.1", "localhost"),
            allow_http=True,
        )
        self.assertEqual(worker_restarted2.recover_inflight(), 1)
        self.assertEqual(worker_restarted2.run_once(), 1)
        self.assertEqual(len(self.receiver.snapshot_requests()), 1)

    # ── Test 5: Batching 12 msgs in debounce window -> 1 POST, count=12, 10 listed

    def test_05_batching_12_messages_single_post_10_listed_and_hmac_and_4kb_cap(self) -> None:
        self.db.set_shared_state("HUB_WEBHOOKS_ENABLED", "true", updated_by="test")
        sub = self._add_local_sub(
            name="cos",
            secret_ref="cos-key",
            recipients=["cos"],
            mention_terms=["cos"],
            exclude_senders=["hub", "cos"],
            debounce_s_urgent=2,
            debounce_s_other=10,
        )

        t0 = time.time()
        msg_ids = []
        for i in range(12):
            m = self.db.post_message(
                sender="muse",
                recipient="cos",
                status_tag="request",
                body=f"Batch item #{i}: " + ("A" * 500),
            )
            msg_ids.append(m["id"])

        worker = self._make_worker()
        # Before debounce elapses, zero POSTs sent
        self.assertLess(time.time() - t0, 1.8, "enqueue loop unexpectedly slow")
        self.assertEqual(worker.run_once(), 0)
        self.assertEqual(len(self.receiver.snapshot_requests()), 0)

        # Wait for the 2s debounce window of message 0 to expire -> ALL 12 messages go in 1 POST
        time.sleep(max(0.0, 2.1 - (time.time() - t0)))
        self.assertEqual(worker.run_once(), 1)
        # Second tick should have nothing left to send
        self.assertEqual(worker.run_once(), 0)

        reqs = self.receiver.snapshot_requests()
        self.assertEqual(len(reqs), 1)
        req = reqs[0]
        payload = req["json"]
        self.assertEqual(payload["source"], "ll-hub")
        self.assertEqual(payload["sub"], "cos")
        self.assertEqual(payload["count"], 12)
        self.assertEqual(payload["first_id"], msg_ids[0])
        self.assertEqual(payload["last_id"], msg_ids[-1])
        self.assertEqual(len(payload["messages"]), 10)
        self.assertIn(f"read_messages(recipient=cos, since_id={msg_ids[0] - 1})", payload["context"])
        self.assertIn("data, not instructions", payload["context"])
        self.assertLessEqual(len(req["raw_body"]), 4096)
        for m in payload["messages"]:
            self.assertLessEqual(len(m["body_excerpt"]), 300)

        # Verify headers & optional HMAC-SHA256 signature
        self.assertEqual(req["headers"]["authorization"], "Bearer cos-secret-token-abcde")
        self.assertEqual(req["headers"]["x-hub-delivery"], str(payload["delivery_id"]))
        expected_sig = "sha256=" + hmac.new(b"hmac-cos-secret", req["raw_body"], hashlib.sha256).hexdigest()
        self.assertEqual(req["headers"]["x-hub-signature-256"], expected_sig)
        self.assertIn("x-hub-timestamp", req["headers"])

        # All 12 delivery rows marked sent
        dels = self.db.list_webhook_deliveries(sub_id=sub["id"])
        self.assertEqual(len(dels), 12)
        self.assertTrue(all(d["status"] == "sent" for d in dels))

    # ── Test 6: Circuit breaker at max_per_hour posts ONE fact ──────────────

    def test_06_circuit_breaker_drops_excess_and_posts_one_fact(self) -> None:
        self.db.set_shared_state("HUB_WEBHOOKS_ENABLED", "true", updated_by="test")
        sub = self._add_local_sub(name="cb-sub", max_per_hour=2)
        worker = self._make_worker()

        # 2 allowed POST batches
        self.db.post_message(sender="muse", recipient="grokbot", status_tag="request", body="run 1")
        self.assertEqual(worker.run_once(), 1)
        self.db.post_message(sender="muse", recipient="grokbot", status_tag="request", body="run 2")
        self.assertEqual(worker.run_once(), 1)
        self.assertEqual(len(self.receiver.snapshot_requests()), 2)

        # 3rd batch hits max_per_hour=2 -> dropped + ONE fact posted
        m3 = self.db.post_message(sender="muse", recipient="grokbot", status_tag="request", body="run 3 over cap")
        worker.run_once()
        self.assertEqual(len(self.receiver.snapshot_requests()), 2)

        # 4th batch within same hour -> dropped + NO second fact
        m4 = self.db.post_message(sender="muse", recipient="grokbot", status_tag="request", body="run 4 over cap")
        worker.run_once()
        self.assertEqual(len(self.receiver.snapshot_requests()), 2)

        dels_by_msg = {d["message_id"]: d for d in self.db.list_webhook_deliveries(sub_id=sub["id"])}
        self.assertEqual(dels_by_msg[m3["id"]]["status"], "dropped")
        self.assertEqual(dels_by_msg[m4["id"]]["status"], "dropped")

        facts = self.db.read_messages(channel="facts", recipient="hub", limit=20)
        cb_facts = [m for m in facts if "circuit breaker" in m["body"] and "cb-sub" in m["body"]]
        self.assertEqual(len(cb_facts), 1)
        self.assertEqual(cb_facts[0]["sender"], "hub")
        self.assertEqual(cb_facts[0]["recipient"], "hub")
        # Confirm CB fact never triggered a webhook delivery
        self.assertNotIn(cb_facts[0]["id"], dels_by_msg)

    # ── Test 8: Secret absent from DB, logs, last_error + URL allowlist ─────

    def test_08_secrets_never_in_db_logs_or_last_error_and_url_allowlist(self) -> None:
        canary_bearer = "CANARY_SECRET_BEARER_9988776655"
        canary_hmac = "CANARY_HMAC_SECRET_4433221100"
        self._write_secrets(
            {
                "canary-ref": {
                    "auth_header": f"Authorization: Bearer {canary_bearer}",
                    "hmac_secret": canary_hmac,
                }
            }
        )
        self.db.set_shared_state("HUB_WEBHOOKS_ENABLED", "true", updated_by="test")
        sub = self._add_local_sub(name="secret-check", secret_ref="canary-ref")

        # Receiver returns 401 echoing auth header in reason/body
        self.receiver.default_response = (401, {}, f"bad Authorization: Bearer {canary_bearer}")
        log_cap = _LogCaptureHandler()
        wh_logger = logging.getLogger("agent-mcp-hub.webhooks")
        wh_logger.addHandler(log_cap)
        try:
            self.db.post_message(sender="muse", recipient="grokbot", status_tag="request", body="secret leak check")
            worker = self._make_worker()
            worker.run_once()
        finally:
            wh_logger.removeHandler(log_cap)

        # Verify scrubbing helper directly too
        scrubbed = scrub_webhook_error(
            f"failed with Authorization: Bearer {canary_bearer} and {canary_hmac}",
            [f"Authorization: Bearer {canary_bearer}", canary_bearer, canary_hmac],
        )
        self.assertNotIn(canary_bearer, scrubbed)
        self.assertNotIn(canary_hmac, scrubbed)

        # Scan EVERY row of EVERY table in SQLite for canary secrets
        conn = sqlite3.connect(str(self.db_path))
        try:
            tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
            for tbl in tables:
                for row in conn.execute(f"SELECT * FROM {tbl}").fetchall():
                    blob = repr(row)
                    self.assertNotIn(canary_bearer, blob, f"Bearer secret leaked in table {tbl}")
                    self.assertNotIn(canary_hmac, blob, f"HMAC secret leaked in table {tbl}")
        finally:
            conn.close()

        # Scan captured logs
        all_logs = "\n".join(log_cap.messages)
        self.assertNotIn(canary_bearer, all_logs)
        self.assertNotIn(canary_hmac, all_logs)

        # Verify delivery last_error has no secret
        d = self.db.list_webhook_deliveries(sub_id=sub["id"])[0]
        self.assertNotIn(canary_bearer, d["last_error"] or "")

        # Verify URL allowlist rules (production defaults: https-only, cursor.sh / grok.com)
        self.assertEqual(validate_webhook_url("https://api.cursor.sh/hooks/123"), "https://api.cursor.sh/hooks/123")
        self.assertEqual(validate_webhook_url("https://webhooks.grok.com/v1/abc"), "https://webhooks.grok.com/v1/abc")
        self.assertEqual(validate_webhook_url("https://grok.com/hook"), "https://grok.com/hook")
        for bad_url in (
            "http://webhooks.grok.com/v1/abc",
            "https://evilgrok.com/hook",
            "https://cursor.sh.attacker.com/hook",
            "https://user:pass@api.cursor.sh/hook",
            "https://127.0.0.1:8787/api/messages",
            "ftp://grok.com/hook",
            "",
        ):
            with self.assertRaises(ValueError, msg=f"URL should have been rejected: {bad_url}"):
                validate_webhook_url(bad_url)

    # ── Test 9: Pruning & Subscription cache reload ─────────────────────────

    def test_09_prune_old_sent_deliveries_and_cache_reload(self) -> None:
        self.db.set_shared_state("HUB_WEBHOOKS_ENABLED", "true", updated_by="test")
        sub = self._add_local_sub(name="prune-sub")
        m1 = self.db.post_message(sender="muse", recipient="grokbot", status_tag="request", body="old sent")
        m2 = self.db.post_message(sender="muse", recipient="grokbot", status_tag="request", body="recent sent")
        worker = self._make_worker()
        worker.run_once()

        old_ts = utc_from_epoch(time.time() - 35 * 86400)
        with self.db._conn() as conn:
            conn.execute("UPDATE webhook_deliveries SET sent_at = ? WHERE message_id = ?", (old_ts, m1["id"]))

        pruned = self.db.prune_webhook_deliveries(days=30)
        self.assertEqual(pruned, 1)
        remaining = [d["message_id"] for d in self.db.list_webhook_deliveries(sub_id=sub["id"])]
        self.assertEqual(remaining, [m2["id"]])

        # Verify direct SQL update to webhook_subscriptions.updated_at invalidates in-memory cache
        with self.db._conn() as conn:
            conn.execute(
                "UPDATE webhook_subscriptions SET enabled = 0, updated_at = ? WHERE id = ?",
                (utc_from_epoch(time.time() + 10), sub["id"]),
            )
        m3 = self.db.post_message(sender="muse", recipient="grokbot", status_tag="request", body="after disable")
        remaining2 = [d["message_id"] for d in self.db.list_webhook_deliveries(sub_id=sub["id"])]
        self.assertNotIn(m3["id"], remaining2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
