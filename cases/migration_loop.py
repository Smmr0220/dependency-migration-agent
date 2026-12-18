"""Decide whether to plan another repair using observed checks and the actual patch."""

from collections.abc import Callable, Sequence


class MigrationLoop:
    def __init__(self, tests: Sequence[str], failure_signature: Callable[[dict], object]):
        if not tests:
            raise ValueError("A migration needs registered checks")
        self.tests = tuple(tests)
        self.failure_signature = failure_signature
        self.report: dict | None = None
        self.plan: str | None = None
        self.attempt = 0
        self.stop_reason: str | None = None
        self._previous_retest: tuple[object, str] | None = None

    def begin(self, plan: str) -> None:
        if self.stop_reason or self.plan or not self.report or self.report.get("status") != "failed" or not plan.strip():
            raise ValueError("A new plan requires an observed failure and an open planning step")
        self.attempt += 1
        self.plan = plan

    def observe(self, report: dict, patch_sha256: str) -> str:
        if self.stop_reason:
            raise ValueError("The migration already stopped")
        was_applying = self.plan is not None
        self.plan = None
        self.report = report
        if report.get("status") == "passed":
            tests = report.get("tests", {})
            passed_all = (
                set(tests) == set(self.tests)
                and report.get("tests_run") == len(self.tests)
                and all(outcome.get("status") == "passed" for outcome in tests.values())
            )
            self.stop_reason = "public_passed" if passed_all else "check_error"
        elif report.get("status") != "failed":
            self.stop_reason = "check_error"
        elif was_applying:
            current = self.failure_signature(report), patch_sha256
            if current == self._previous_retest:
                self.stop_reason = "stalled"
            self._previous_retest = current
        return self.stop_reason or ("replan" if was_applying else "inspect")
