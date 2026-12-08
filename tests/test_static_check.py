"""Self-tests for scripts/static_check.py AST lint, hygiene, and repo contracts."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from scripts import static_check

REPO_ROOT = Path(__file__).resolve().parent.parent


class StaticCheckTests(unittest.TestCase):
    def test_current_repository_passes_all_static_checks(self) -> None:
        errors = static_check.run_all_checks(REPO_ROOT)
        self.assertEqual(errors, [], f"Static check failed:\n" + "\n".join(errors))

    def test_ast_lint_catches_disallowed_constructs(self) -> None:
        bad_sources = [
            ("bare except", "try:\n    pass\nexcept:\n    pass\n", "bare 'except:'"),
            ("broad except", "try:\n    pass\nexcept Exception:\n    pass\n", "broad 'except Exception'"),
            ("dynamic eval", "x = eval('1+1')\n", "disallowed dynamic call eval()"),
            ("shell true", "import subprocess\nsubprocess.run('ls', shell=True)\n", "shell=True"),
            ("unused import", "import json\nx = 1\n", "unused import 'json'"),
            ("dead helper", "def _unused_helper():\n    return 1\n", "unused private helper '_unused_helper'"),
            ("disallowed import", "import third_party_fake_pkg\nprint(third_party_fake_pkg)\n", "disallowed import"),
        ]
        for name, src, expected in bad_sources:
            with self.subTest(name=name):
                errs = static_check.check_python_source(src, "publish_snapshot.py", "root")
                self.assertTrue(any(expected in e for e in errs), f"Expected {expected!r} in {errs}")

    def test_public_hygiene_catches_synthetic_leaks(self) -> None:
        # Construct synthetic test values dynamically so this test file stays hygiene-clean.
        fake_gh = "ghp_" + "A" * 36
        fake_aws = "AKIA" + "1234567890ABCDEF"
        fake_pem = "-----BEGIN " + "RSA PRIVATE KEY-----"
        fake_ts = "host-1." + "tail1234ab" + ".ts.net"
        fake_ip = "192." + "168.1.42"
        fake_home = "/" + "Users" + "/someone/secret.txt"
        fake_email = "user" + "@" + "example.invalid"

        cases = [
            ("GitHub classic token", f"TOKEN = '{fake_gh}'"),
            ("AWS access key", f"KEY = '{fake_aws}'"),
            ("private key block", fake_pem),
            ("Tailscale domain", f"url = 'https://{fake_ts}'"),
            ("private RFC1918 IP", f"host = '{fake_ip}'"),
            ("local user home path", f"p = '{fake_home}'"),
            ("email address", f"contact: {fake_email}"),
        ]
        for expected, sample in cases:
            with self.subTest(expected=expected):
                errs = static_check.check_public_hygiene(sample, "docs/sample.md")
                self.assertTrue(any(expected in e for e in errs), f"Expected {expected!r} in {errs}")

    def test_unused_export_check_flags_unreferenced_public_symbol(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            (root / "scripts").mkdir()
            (root / "scripts" / "demo.py").write_text(
                "def orphan_public_fn():\n    return 42\n", encoding="utf-8"
            )
            errs = static_check.check_unused_exports(root)
            self.assertTrue(any("unused public export 'orphan_public_fn'" in e for e in errs), errs)


if __name__ == "__main__":
    unittest.main()
