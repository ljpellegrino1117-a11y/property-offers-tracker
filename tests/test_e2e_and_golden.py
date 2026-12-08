"""Golden fixture, subprocess CLI end-to-end, and checked-in snapshot tests."""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

import publish_snapshot as ps
from scripts import static_check

REPO_ROOT = Path(__file__).resolve().parent.parent
FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"
GOLDEN_EXPORT = FIXTURES_DIR / "golden_export.json"
GOLDEN_HTML = FIXTURES_DIR / "golden_board.html"
FIXED_GENERATED_AT = datetime(2026, 12, 8, 18, 45, tzinfo=timezone.utc)


class GoldenAndEndToEndTests(unittest.TestCase):
    def test_golden_render_matches_fixture_byte_for_byte(self) -> None:
        raw = json.loads(GOLDEN_EXPORT.read_text(encoding="utf-8"))
        board = ps.sanitize(raw["data"])
        rendered = ps.render(board, generated_at=FIXED_GENERATED_AT)
        expected = GOLDEN_HTML.read_text(encoding="utf-8")
        self.assertEqual(rendered, expected)
        self.assertEqual(ps.find_audit_violations(rendered), [])

    def test_cli_end_to_end_wrapped_and_unwrapped_exports(self) -> None:
        raw = json.loads(GOLDEN_EXPORT.read_text(encoding="utf-8"))
        variants = [("wrapped", raw), ("unwrapped", raw["data"])]

        for label, payload in variants:
            with self.subTest(variant=label):
                with tempfile.TemporaryDirectory() as tmpdir:
                    work = Path(tmpdir)
                    script_copy = work / "publish_snapshot.py"
                    shutil.copy2(REPO_ROOT / "publish_snapshot.py", script_copy)
                    export_file = work / "export.json"
                    export_file.write_text(json.dumps(payload), encoding="utf-8")

                    proc = subprocess.run(
                        [sys.executable, str(script_copy), str(export_file)],
                        cwd=work,
                        capture_output=True,
                        text=True,
                    )
                    self.assertEqual(proc.returncode, 0, f"stderr: {proc.stderr}")
                    self.assertIn("audit passed", proc.stdout)

                    out_html = (work / "index.html").read_text(encoding="utf-8")
                    self.assertEqual(static_check.check_html_snapshot(out_html, "index.html"), [])
                    self.assertIn("100 Example Ave", out_html)
                    self.assertNotIn("Hidden Agent Name", out_html)

    def test_cli_refuses_audit_leak_without_overwriting_existing_index(self) -> None:
        raw = json.loads(GOLDEN_EXPORT.read_text(encoding="utf-8"))
        # Inject a phone number into a whitelisted field so sanitize keeps it and audit must block it.
        raw["data"]["properties"][0]["terms"] = "Call 555-867-5309 for keys"

        with tempfile.TemporaryDirectory() as tmpdir:
            work = Path(tmpdir)
            script_copy = work / "publish_snapshot.py"
            shutil.copy2(REPO_ROOT / "publish_snapshot.py", script_copy)
            existing = work / "index.html"
            existing.write_text("PREVIOUS_GOOD_SNAPSHOT", encoding="utf-8")
            export_file = work / "leaky.json"
            export_file.write_text(json.dumps(raw), encoding="utf-8")

            proc = subprocess.run(
                [sys.executable, str(script_copy), str(export_file)],
                cwd=work,
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("AUDIT FAILED", proc.stderr)
            self.assertEqual(existing.read_text(encoding="utf-8"), "PREVIOUS_GOOD_SNAPSHOT")

    def test_cli_rejects_invalid_export_without_overwriting_existing_index(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            work = Path(tmpdir)
            script_copy = work / "publish_snapshot.py"
            shutil.copy2(REPO_ROOT / "publish_snapshot.py", script_copy)
            existing = work / "index.html"
            existing.write_text("PREVIOUS_GOOD_SNAPSHOT", encoding="utf-8")
            export_file = work / "bad.json"
            export_file.write_text(json.dumps({"not_properties": []}), encoding="utf-8")

            proc = subprocess.run(
                [sys.executable, str(script_copy), str(export_file)],
                cwd=work,
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertEqual(existing.read_text(encoding="utf-8"), "PREVIOUS_GOOD_SNAPSHOT")

    def test_checked_in_snapshots_pass_audit_and_structure(self) -> None:
        for html_path in [REPO_ROOT / "index.html", *sorted((REPO_ROOT / "snapshots").glob("*.html"))]:
            with self.subTest(path=html_path.name):
                rel = str(html_path.relative_to(REPO_ROOT))
                errs = static_check.check_html_snapshot(html_path.read_text(encoding="utf-8"), rel)
                self.assertEqual(errs, [], f"{rel} failed checks: {errs}")


if __name__ == "__main__":
    unittest.main()
