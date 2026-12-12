"""Unit and runtime boundary contract tests for publish_snapshot.py."""
from __future__ import annotations

import contextlib
import io
import math
import unittest
from datetime import datetime, timezone

import publish_snapshot as ps


class MoneyTests(unittest.TestCase):
    def test_valid_amounts_unchanged(self) -> None:
        self.assertIsNone(ps.money(None))
        self.assertEqual(ps.money(0), "$0")
        self.assertEqual(ps.money(300000), "$300,000")
        self.assertEqual(ps.money(449900.4), "$449,900")
        self.assertEqual(ps.money(449900.6), "$449,901")
        self.assertEqual(ps.money(-1250), "$-1,250")

    def test_invalid_amounts_rejected(self) -> None:
        for bad in (True, False, "300000", math.nan, math.inf, -math.inf, [100]):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    ps.money(bad)


class CleanUrlAndEscTests(unittest.TestCase):
    def test_clean_url_strips_query_and_handles_empty(self) -> None:
        self.assertIsNone(ps.clean_url(None))
        self.assertIsNone(ps.clean_url(""))
        self.assertEqual(
            ps.clean_url("https://example.invalid/listing/123?uniqueListingId=999&ref=abc"),
            "https://example.invalid/listing/123",
        )
        self.assertEqual(
            ps.clean_url("https://example.invalid/listing/123"),
            "https://example.invalid/listing/123",
        )

    def test_esc_escapes_html_and_quotes(self) -> None:
        self.assertEqual(ps.esc(None), "")
        self.assertEqual(
            ps.esc("<script>alert('x')</script> & \"y\""),
            "&lt;script&gt;alert(&#x27;x&#x27;)&lt;/script&gt; &amp; &quot;y&quot;",
        )


class DateFormattingTests(unittest.TestCase):
    def test_date_only_does_not_shift_day_backwards(self) -> None:
        # Regression test for midnight-UTC to ET off-by-one bug.
        for raw in (
            "2026-12-21",
            "2026-12-21T00:00Z",
            "2026-12-21T00:00:00Z",
            "2026-12-21T00:00:00.000Z",
            "2026-12-21T00:00:00+00:00",
        ):
            with self.subTest(raw=raw):
                self.assertEqual(ps.fmt_date(raw), "Dec 21, 2026")

    def test_timestamp_converts_to_eastern_time(self) -> None:
        # Standard time (EST = UTC-5)
        self.assertEqual(
            ps.fmt_date("2026-12-07T23:39:00Z", with_time=True),
            "Dec 7, 2026 · 6:39 PM ET",
        )
        # Daylight saving time (EDT = UTC-4)
        self.assertEqual(
            ps.fmt_date("2026-07-04T16:05:00Z", with_time=True),
            "Jul 4, 2026 · 12:05 PM ET",
        )

    def test_invalid_or_empty_dates(self) -> None:
        self.assertIsNone(ps.fmt_date(None))
        self.assertIsNone(ps.fmt_date(""))
        self.assertEqual(ps.fmt_date("TBD"), "TBD")


class SanitizeAndAuditTests(unittest.TestCase):
    def test_sanitize_drops_non_whitelisted_sensitive_fields(self) -> None:
        fake_email = "broker" + "@" + "example.invalid"
        raw = {
            "lastRefreshAt": "2026-12-08T18:00:00Z",
            "properties": [
                {
                    "address": "100 Example Ave",
                    "city": "Springfield",
                    "status": "offer_out",
                    "rank": 1,
                    "askPrice": 350000,
                    "offerPrice": 280000,
                    "listingUrl": "https://example.invalid/p/1?uniqueListingId=12345",
                    # Disallowed sensitive fields that must be stripped:
                    "agentName": "Private Broker",
                    "agentPhone": "555-019-2834",
                    "agentEmail": fake_email,
                    "lastContact": "called yesterday",
                    "nextStep": "counter at 290k",
                    "standing": "internal flag",
                    "listingNote": "private narrative",
                    "cocSummary": "internal summary",
                    "offerCeiling": 310000,
                    "uwInputs": {"secret": True},
                    "internalId": "1a0123456789abcdef",
                }
            ],
            "deadlines": [
                {
                    "propertyLabel": "100 Example Ave, Springfield",
                    "title": "Inspection ends",
                    "dueDate": "2026-12-15",
                    "status": "open",
                    "workstream": "Inspection",
                    "detail": "private detail",
                    "owner": "internal owner",
                }
            ],
        }
        board = ps.sanitize(raw)
        prop = board["properties"][0]
        dl = board["deadlines"][0]
        self.assertEqual(set(prop.keys()), ps.ALLOWED_PROPERTY_KEYS)
        self.assertEqual(set(dl.keys()), ps.ALLOWED_DEADLINE_KEYS)
        self.assertEqual(prop["listingUrl"], "https://example.invalid/p/1")
        page = ps.render(board, generated_at=datetime(2026, 12, 8, 18, 0, tzinfo=timezone.utc))
        self.assertEqual(ps.find_audit_violations(page), [])
        for leaked in ("Private Broker", "555-019-2834", fake_email, "310000", "private detail", "internal owner"):
            self.assertNotIn(leaked, page)

    def test_sanitize_handles_null_deadlines(self) -> None:
        board = ps.sanitize({"properties": [], "deadlines": None})
        self.assertEqual(board["deadlines"], [])

    def test_audit_detects_each_forbidden_pattern(self) -> None:
        fake_email = "person" + "@" + "example.invalid"
        fake_path = "/" + "home" + "/hatch/notes.md"
        samples = [
            ("phone", "Call 555-123-4567 today"),
            ("email", f"Write to {fake_email}"),
            ("MLS", "Listed on MLS 99999"),
            ("MLS", "https://example.invalid/?uniqueListingId=42"),
            ("file path", f"See {fake_path}"),
            ("internal id", "ref 1a0123456789abcdef in logs"),
            ("internal id", "triggered by routine_runs"),
        ]
        for expected_kind, text in samples:
            with self.subTest(expected_kind=expected_kind, text=text):
                violations = ps.find_audit_violations(text)
                self.assertTrue(any(v.startswith(expected_kind) for v in violations), violations)
                buf = io.StringIO()
                with contextlib.redirect_stderr(buf):
                    with self.assertRaises(SystemExit) as ctx:
                        ps.audit(text)
                self.assertEqual(ctx.exception.code, 1)
                self.assertIn("AUDIT FAILED:", buf.getvalue())


class RuntimeBoundaryContractTests(unittest.TestCase):
    def _valid_prop(self, **overrides) -> dict:
        base = {k: None for k in ps.ALLOWED_PROPERTY_KEYS}
        base.update({"address": "100 Example Ave", "city": "Springfield", "status": "evaluating"})
        base.update(overrides)
        return base

    def test_validate_export_rejects_bad_shapes(self) -> None:
        for bad in (
            [],
            {},
            {"properties": "not-a-list"},
            {"properties": ["not-a-dict"]},
            {"properties": [], "deadlines": "not-a-list"},
            {"properties": [], "deadlines": [123]},
            {"properties": [], "lastRefreshAt": 12345},
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    ps.validate_export(bad)  # type: ignore[arg-type]

    def test_validate_board_rejects_unknown_status(self) -> None:
        board = {"properties": [self._valid_prop(status="unknown_bucket")], "deadlines": []}
        with self.assertRaises(ValueError):
            ps.render(board)

    def test_validate_board_rejects_non_whitelisted_keys(self) -> None:
        prop = self._valid_prop()
        prop["offerCeiling"] = 999999
        board = {"properties": [prop], "deadlines": []}
        with self.assertRaises(ValueError):
            ps.validate_board(board)

    def test_validate_board_rejects_unsafe_url_schemes_and_queries(self) -> None:
        for bad_url in (
            "javascript:alert(1)",
            "file:///etc/passwd",
            "https://example.invalid/a?x=1",
        ):
            with self.subTest(bad_url=bad_url):
                board = {"properties": [self._valid_prop(listingUrl=bad_url)], "deadlines": []}
                with self.assertRaises(ValueError):
                    ps.validate_board(board)

    def test_validate_board_rejects_non_finite_or_bool_prices(self) -> None:
        for key in ("askPrice", "offerPrice"):
            for bad_val in (True, math.nan, math.inf, "250000"):
                with self.subTest(key=key, bad_val=bad_val):
                    board = {"properties": [self._valid_prop(**{key: bad_val})], "deadlines": []}
                    with self.assertRaises(ValueError):
                        ps.validate_board(board)


class PublishTargetTests(unittest.TestCase):
    def test_publish_target_uses_org_owner_and_pages_url(self) -> None:
        self.assertEqual(ps.OWNER, "luxury-lodging")
        self.assertEqual(ps.REPO, "property-offers-tracker")
        self.assertEqual(ps.PAGES_URL, "https://luxury-lodging.github.io/property-offers-tracker/")


if __name__ == "__main__":
    unittest.main()
