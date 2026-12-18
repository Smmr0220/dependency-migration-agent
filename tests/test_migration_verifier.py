"""Regression checks for verdicts that could otherwise produce a false pass."""

import json
import platform
import subprocess
import sys
from pathlib import Path

import pytest

CASES = Path(__file__).resolve().parents[1] / "cases"


def test_scope_checked_before_running_candidate(tmp_path):
    patch = tmp_path / "new-file.patch"
    patch.write_text(
        "diff --git a/log.txt b/log.txt\nnew file mode 100644\n--- /dev/null\n+++ b/log.txt\n@@ -0,0 +1 @@\n+new file\n"
    )
    run = subprocess.run(
        [sys.executable, CASES / "verify.py", "parcel-code", "--patch", patch, "--python", tmp_path / "unused-interpreter"],
        capture_output=True,
        text=True,
        check=False,
    )
    report = json.loads(run.stdout)
    assert (run.returncode, report["status"], report["stage"], report["tests_run"]) == (2, "rejected", "scope", 0)


@pytest.mark.parametrize(
    ("application", "decorator", "stage", "count", "outcome"),
    [
        ("value = 1", "@unittest.skip('disabled')", "tests", 1, "skipped"),
        ("raise ImportError('unavailable')", "", "import", 0, "not_run"),
    ],
)
def test_registered_method_must_pass(tmp_path, application, decorator, stage, count, outcome):
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    (checkout / "app.py").write_text(application)
    (tmp_path / "probe.py").write_text(
        f"import unittest\nfrom app import value\nclass Checks(unittest.TestCase):\n"
        f"    {decorator}\n    def test_value(self):\n        self.assertEqual(value, 1)\n"
    )
    test_id = "probe.Checks.test_value"
    request = {
        "environment": {"python": platform.python_version()},
        "extra_dir": None,
        "module": "app",
        "case_dir": str(tmp_path),
        "native_sources": [],
        "tests": [test_id],
    }
    path = tmp_path / "result.json"
    subprocess.run(
        [sys.executable, "-I", "-B", CASES / "_run_checks.py", path],
        cwd=checkout,
        input=json.dumps(request),
        text=True,
        check=True,
    )
    report = json.loads(path.read_text())
    assert (report["status"], report["stage"], report["tests_run"]) == ("failed", stage, count)
    assert report["tests"][test_id]["status"] == outcome
