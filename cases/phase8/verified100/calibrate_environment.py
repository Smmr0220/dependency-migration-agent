"""Evaluator-only control. Apply the upstream reference in a disposable checkout and retain only the test outcome."""

import argparse
import json
import subprocess
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory

from prepare import BASE, DATA, HERE, git, rows, save
from suite import official_test

EVIDENCE = HERE / "evidence"


def control(job):
    row, patch_bytes = job
    destination = EVIDENCE / "controls" / (row["id"] + ".json")
    if destination.is_file() and json.loads(destination.read_bytes())["status"] == "confirmed":
        return "confirmed"
    screen = EVIDENCE / "target" / (row["id"] + ".json")
    if not screen.is_file() or json.loads(screen.read_bytes())["status"] != "target_failed":
        return "awaiting_reproduced_failure"
    with TemporaryDirectory(prefix="tm-evaluator-only-") as scratch:
        work = Path(scratch) / "source"
        try:
            git(work.parent, "clone", "-q", "--no-hardlinks", "--", str(BASE / "original" / row["slug"]), str(work))
            subprocess.run(["patch", "--batch", "--forward", "--fuzz=0", "-p0", "-d", work], input=patch_bytes,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
            outcome = official_test(row, work)
            outcome.pop("output")
            if not outcome["passed"]:
                status = "reference_test_failed"
            elif outcome["reported_tests"] != row["test_count"]:
                status = "reference_count_mismatch"
            else:
                status = "confirmed"
            result = dict(status=status, expected_tests=row["test_count"], observed=outcome)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            result = dict(status="control_error", detail=type(error).__name__)
    save(destination, result)
    print(row["id"], result["status"], flush=True)
    return result["status"]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ids", nargs="+")
    parser.add_argument("--jobs", type=int, default=3)
    args = parser.parse_args()
    items = rows()  # Enforces the public dataset digest before the separate grader reads the reference bytes.
    jobs = [(r, json.loads(line)["gold_patch"].encode()) for r, line in zip(items, DATA.read_bytes().splitlines(), strict=True)
            if not args.ids or r["id"] in args.ids]
    with ThreadPoolExecutor(max_workers=args.jobs) as pool:
        print(dict(Counter(pool.map(control, jobs))), flush=True)
