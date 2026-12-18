"""Give the GeoJSON development agent feedback on its current checkout."""

import json
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import ClassVar

from verify import CACHE, CASES, suite_digest

from corecoder.tools.base import Tool

PUBLIC_CASE = "geojson-pydantic"
PUBLIC_TESTS = (
    "check_point_wkt.PointWktTest.test_preserves_longitude_latitude_order",
    "check_western_point.WesternPointWktTest.test_preserves_negative_longitude",
)
TARGET_PYTHON = CACHE / PUBLIC_CASE / "v2" / "bin" / "python"


class RunPublicChecks(Tool):
    name = "run_public_checks"
    description = "Run the registered public behavior checks on the current task checkout in the target environment."
    parameters: ClassVar[dict] = {"type": "object", "properties": {}, "additionalProperties": False}

    def __init__(self, checkout: Path, case_id: str, registry: dict):
        if case_id != PUBLIC_CASE or registry["cases"][case_id]["split"] != "development":
            raise ValueError("No public checks configured for this case")
        case = registry["cases"][case_id]
        if tuple(case["tests"]) != PUBLIC_TESTS:
            raise ValueError("The registered suite differs from the approved public tests")
        self.checkout = checkout.resolve(strict=True)
        self.case_dir = CASES / case_id
        self.suite_hash = case["suite_sha256"]
        self.timeout = registry["comparison"]["verification_timeout_seconds"]
        self.request = {
            "tests": PUBLIC_TESTS,
            "module": case["module"],
            "case_dir": str(self.case_dir),
            "environment": registry["environments"]["v2"],
            "extra_dir": None,
            "native_sources": [],  # The independent verifier enforces the native-V2 source policy.
        }

    def _run(self) -> dict:
        if suite_digest(self.case_dir, PUBLIC_TESTS) != self.suite_hash:
            return {"status": "error", "stage": "suite", "tests_run": 0, "detail": "The registered public suite has changed."}
        with TemporaryDirectory(prefix="corecoder-public-result-") as scratch:
            result = Path(scratch) / "behavior.json"
            process = subprocess.run(
                [TARGET_PYTHON, "-I", "-B", CASES / "_run_checks.py", result],
                cwd=self.checkout,
                input=json.dumps(self.request),
                text=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
                timeout=self.timeout,
            )
            if process.returncode or not result.is_file():
                raise ValueError(f"Public check process exited {process.returncode} without a usable verdict")
            report = json.loads(result.read_text(encoding="utf-8"))

        feedback = {key: report[key] for key in ("status", "stage", "tests_run", "tests")}
        if "detail" in report:
            feedback["detail"] = report["detail"]
        for outcome in [feedback, *feedback["tests"].values()]:
            if "detail" in outcome:
                outcome["detail"] = self._short_detail(outcome["detail"])
        return feedback

    def _short_detail(self, detail: str) -> str:
        detail = detail.replace(str(self.checkout) + "/", "")
        detail = detail.replace(str(TARGET_PYTHON.parent.parent) + "/", "<v2>/")
        detail = detail.replace(str(CASES) + "/", "<checks>/").strip()
        return detail if len(detail) <= 2000 else "…\n" + detail[-2000:]

    def execute(self) -> str:
        try:
            feedback = self._run()
        except subprocess.TimeoutExpired:
            feedback = {"status": "error", "stage": "timeout", "tests_run": None, "detail": f"Exceeded {self.timeout}s"}
        except (OSError, ValueError, KeyError) as exc:
            feedback = {"status": "error", "stage": "worker", "tests_run": None, "detail": self._short_detail(str(exc))}
        return json.dumps(feedback, ensure_ascii=False)
