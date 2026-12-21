"""Importing the package is enough to keep secrets out of the logs."""
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CODE = """
import logging
import sitewatch
logging.basicConfig(level=logging.INFO)
logging.getLogger("httpx").warning("HTTP Request: %s %s", "GET", "https://api.example.com/x?token=abc123def456&page=2")
logging.getLogger("other").warning("sent %s", "example-value-42")
"""


def test_importing_the_package_redacts_every_logger():
    r = subprocess.run([sys.executable, "-c", CODE], cwd=ROOT, capture_output=True, text=True, timeout=120,
                       env={**os.environ, "PYTHONPATH": str(ROOT), "EXAMPLE_API_KEY": "example-value-42"})
    assert r.returncode == 0, r.stderr
    assert "abc123def456" not in r.stderr and "example-value-42" not in r.stderr
    assert "x?token=<redacted>&page=2" in r.stderr         # the rest of the line survives
    assert "sent <redacted:EXAMPLE_API_KEY>" in r.stderr
