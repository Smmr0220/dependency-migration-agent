"""Score the raw candidate against the public and previously withheld behavior."""

import tempfile
from pathlib import Path

from screen import run_suite
from tasks import PUBLIC_EXAMPLES, SYNTHETIC
from verify import verify

from corecoder.migration.repository import apply_candidate
from corecoder.tools.run_public_checks import RepositoryChecks


def grade(row, task, patch):
    with tempfile.TemporaryDirectory(prefix="stage8-independent-") as scratch:
        work = Path(scratch) / "original"
        sources = task.checkout(work)
        try:
            changed = apply_candidate(sources, patch.read_bytes())
        except ValueError as exc:
            return {"resolved": False, "stage": "scope", "detail": str(exc)}
        public = RepositoryChecks(task, work).run()
        if row["id"] in PUBLIC_EXAMPLES:
            independent = verify(SYNTHETIC, row["id"], "v2", patch, task.target_python)
            hidden_ok = independent["status"] == "passed" and independent["tests_run"] == len(row["hidden"])
            public_ok = public["status"] == "passed" and "1 public example passed" in public.get("output", "")
        else:
            independent = run_suite(task.target_python, work, row["selectors"])
            expected = set(row["public"] + row["hidden"])
            hidden_ok = (
                independent["returncode"] == 0
                and set(independent["cases"]) == expected
                and set(independent["cases"].values()) == {"PASSED"}
            )
            from screen import outcomes

            public_ok = public["status"] == "passed" and outcomes(public["output"]) == {row["public"][0]: "PASSED"}
        return {
            "resolved": bool(changed and public_ok and hidden_ok),
            "stage": "tests",
            "changed": changed,
            "public_ok": public_ok,
            "suite_ok": hidden_ok,
            "public": public,
            "independent": independent,
        }
