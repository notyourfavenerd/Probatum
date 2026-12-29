"""Catch browser bundle syntax errors that the Python suite cannot detect."""
import pathlib
import shutil
import subprocess
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]


class FrontendSyntax(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "Node.js is not installed")
    def test_app_javascript_parses(self):
        subprocess.run([shutil.which("node"), "--check", str(ROOT / "probatum/api/static/app.js")],
                       check=True, capture_output=True, text=True)
