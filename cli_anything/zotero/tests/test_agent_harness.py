from __future__ import annotations

import subprocess
import sys
import unittest
from pathlib import Path


HARNESS_ROOT = Path(__file__).resolve().parents[3]


class AgentHarnessPackagingTests(unittest.TestCase):
    def test_required_files_exist(self):
        required = [
            HARNESS_ROOT / "setup.py",
            HARNESS_ROOT / "pyproject.toml",
            HARNESS_ROOT / "cli_anything" / "zotero" / "zotero_cli.py",
        ]
        for path in required:
            self.assertTrue(path.is_file(), msg=f"missing required file: {path}")

    def test_setup_reports_expected_name(self):
        result = subprocess.run([sys.executable, str(HARNESS_ROOT / "setup.py"), "--name"], cwd=HARNESS_ROOT, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, msg=result.stderr)
        self.assertEqual(result.stdout.strip(), "cli-anything-zotero")

    def test_setup_reports_expected_version(self):
        result = subprocess.run([sys.executable, str(HARNESS_ROOT / "setup.py"), "--version"], cwd=HARNESS_ROOT, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, msg=result.stderr)
        self.assertEqual(result.stdout.strip(), "1.2.1")

    def test_setup_declares_user_facing_entrypoints(self):
        setup_text = (HARNESS_ROOT / "setup.py").read_text(encoding="utf-8")
        self.assertIn('PACKAGE_NAME = "cli-anything-zotero"', setup_text)
        self.assertIn("zotero-cli=cli_anything.zotero.zotero_cli:entrypoint", setup_text)
        self.assertNotIn("zotero-mcp=", setup_text)
