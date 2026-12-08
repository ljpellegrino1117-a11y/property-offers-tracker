"""Deterministic seeded property-based tests for money, dates, sanitization, and rendering."""
from __future__ import annotations

import calendar
import html.parser
import random
import re
import unittest
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import publish_snapshot as ps

SEED = 20261208
ITERATIONS = 200
MONTH_ABBR = [
    "", "Jan", "Feb", "Mar", "Apr", "May", "Jun",
    "Jul", "Aug", "Sep", "Oct", "Nov", "Dec",
]


class _CardAndRowCounter(html.parser.HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.cards = 0
        self.scripts = 0
        self.deadline_rows = 0
        self._in_tbody = False
        self._in_h2 = False
        self._h2_buf: list[str] = []
        self.h2_texts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = dict(attrs)
        if tag == "article" and attr_map.get("class") == "card":
            self.cards += 1
        elif tag == "script":
            self.scripts += 1
        elif tag == "tbody":
            self._in_tbody = True
        elif tag == "tr" and self._in_tbody:
            self.deadline_rows += 1
        elif tag == "h2":
            self._in_h2 = True
            self._h2_buf = []

    def handle_endtag(self, tag: str) -> None:
        if tag == "tbody":
            self._in_tbody = False
        elif tag == "h2" and self._in_h2:
            self._in_h2 = False
            self.h2_texts.append("".join(self._h2_buf))

    def handle_data(self, data: str) -> None:
        if self._in_h2:
            self._h2_buf.append(data)


class PropertyBasedTests(unittest.TestCase):
    def test_money_formatting_properties(self) -> None:
        rng = random.Random(SEED)
        money_rx = re.compile(r"^\$-?(?:0|[1-9]\d{0,2}(?:,\d{3})*)$")
        for _ in range(ITERATIONS):
            if rng.random() < 0.5:
                val = rng.randint(-50_000_000, 50_000_000)
            else:
                val = rng.uniform(-50_000_000, 50_000_000)
            formatted = ps.money(val)
            assert formatted is not None
            self.assertRegex(formatted, money_rx)
            # Round-trip integer magnitude matches Python's banker rounding.
            parsed = int(formatted.replace("$", "").replace(",", ""))
            self.assertEqual(parsed, round(val))

    def test_calendar_date_preservation_property(self) -> None:
        rng = random.Random(SEED + 1)
        suffixes = ["", "T00:00Z", "T00:00:00Z", "T00:00:00.000Z", "T00:00:00+00:00"]
        # Always include leap day and year boundaries.
        explicit_dates = [(2024, 2, 29), (2026, 1, 1), (2026, 12, 31), (2026, 3, 8), (2026, 11, 1)]
        for _ in range(ITERATIONS):
            year = rng.randint(2020, 2035)
            month = rng.randint(1, 12)
            day = rng.randint(1, calendar.monthrange(year, month)[1])
            explicit_dates.append((year, month, day))

        for year, month, day in explicit_dates:
            suffix = rng.choice(suffixes)
            iso = f"{year:04d}-{month:02d}-{day:02d}{suffix}"
            expected = f"{MONTH_ABBR[month]} {day}, {year}"
            self.assertEqual(ps.fmt_date(iso, with_time=False), expected)

    def test_aware_timestamp_eastern_conversion_property(self) -> None:
        rng = random.Random(SEED + 2)
        et_tz = ZoneInfo("America/New_York")
        for _ in range(ITERATIONS):
            year = rng.randint(2024, 2030)
            month = rng.randint(1, 12)
            day = rng.randint(1, calendar.monthrange(year, month)[1])
            hour = rng.randint(0, 23)
            minute = rng.randint(0, 59)
            dt_utc = datetime(year, month, day, hour, minute, tzinfo=timezone.utc)
            iso = dt_utc.strftime("%Y-%m-%dT%H:%M:00Z")
            expected = dt_utc.astimezone(et_tz).strftime("%b %-d, %Y · %-I:%M %p ET")
            self.assertEqual(ps.fmt_date(iso, with_time=True), expected)

    def test_sanitize_whitelist_and_url_stripping_property(self) -> None:
        rng = random.Random(SEED + 3)
        secret_keys = [
            "agentName", "agentPhone", "offerCeiling", "listingNote",
            "standing", "nextStep", "lastContact", "uwRaw", "internalToken",
        ]
        for i in range(ITERATIONS):
            secret_marker = f"SECRETTOKEN{i}XYZ"
            raw_prop = {
                "address": f"{100 + i} Synthetic Way",
                "city": "Exampleville",
                "status": rng.choice(ps.STATUS_ORDER),
                "askPrice": rng.randint(50_000, 2_000_000),
                "offerPrice": rng.randint(40_000, 1_900_000),
                "listingUrl": f"https://example.invalid/prop/{i}?uniqueListingId={i}&utm={secret_marker}",
            }
            for k in rng.sample(secret_keys, k=rng.randint(1, len(secret_keys))):
                raw_prop[k] = f"{secret_marker}-{k}"
            raw_dl = {
                "propertyLabel": f"{100 + i} Synthetic Way",
                "title": "Milestone",
                "dueDate": "2026-12-20",
                "status": rng.choice(["open", "gap", "done"]),
                "workstream": "Closing",
                "detail": f"DETAIL-{secret_marker}",
                "owner": f"OWNER-{secret_marker}",
            }
            board = ps.sanitize({"properties": [raw_prop], "deadlines": [raw_dl]})
            self.assertEqual(set(board["properties"][0].keys()), ps.ALLOWED_PROPERTY_KEYS)
            self.assertEqual(set(board["deadlines"][0].keys()), ps.ALLOWED_DEADLINE_KEYS)
            self.assertNotIn("?", board["properties"][0]["listingUrl"] or "")
            page = ps.render(board, generated_at=datetime(2026, 12, 8, 17, 0, tzinfo=timezone.utc))
            self.assertNotIn(secret_marker, page)
            self.assertEqual(ps.find_audit_violations(page), [])

    def test_render_conservation_and_deadline_invariants(self) -> None:
        rng = random.Random(SEED + 4)
        fixed_ts = datetime(2026, 12, 8, 17, 0, tzinfo=timezone.utc)
        for trial in range(40):
            n_props = rng.randint(0, 25)
            props = []
            for idx in range(n_props):
                props.append({
                    "address": f"{idx + 1} Demo <St> & 'Ave'",
                    "city": "Testburg",
                    "status": rng.choice(ps.STATUS_ORDER),
                    "rank": idx + 1 if rng.random() < 0.6 else None,
                    "askPrice": rng.randint(100_000, 900_000) if rng.random() < 0.8 else None,
                    "offerPrice": rng.randint(80_000, 800_000) if rng.random() < 0.7 else None,
                    "unitsBeds": "2 units / 4 beds",
                    "terms": "<script>alert('xss')</script> clean terms" if idx == 0 else "Standard terms",
                })
            n_dls = rng.randint(0, 12)
            dls = []
            for idx in range(n_dls):
                day = rng.randint(1, 28)
                dls.append({
                    "propertyLabel": f"{idx + 1} Demo St",
                    "title": f"Task {idx}",
                    "dueDate": f"2026-12-{day:02d}" if rng.random() < 0.8 else None,
                    "status": rng.choice(["open", "gap", "done"]),
                    "workstream": "Title",
                })
            board = ps.sanitize({"properties": props, "deadlines": dls, "lastRefreshAt": "2026-12-08T16:30:00Z"})
            page = ps.render(board, generated_at=fixed_ts)

            parser = _CardAndRowCounter()
            parser.feed(page)
            parser.close()

            self.assertEqual(parser.cards, n_props, f"trial {trial}: card count mismatch")
            self.assertEqual(parser.scripts, 0, f"trial {trial}: unescaped script tag")
            self.assertIn(f"{n_props} properties total", page)

            section_counts = [
                int(m.group(1))
                for text in parser.h2_texts
                if (m := re.search(r"\((\d+)\)$", text.strip()))
            ]
            self.assertEqual(sum(section_counts), n_props)

            expected_open_dls = sum(1 for d in dls if d["status"] != "done")
            self.assertEqual(parser.deadline_rows, expected_open_dls)
            self.assertEqual(ps.find_audit_violations(page), [])


if __name__ == "__main__":
    unittest.main()
