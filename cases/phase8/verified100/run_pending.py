"""Run newly calibrated pairs in official order, sharing the local model with the preceding comparison batch."""

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path

from prepare import HERE, ROOT


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--after-comparison", action="store_true", help="Wait until the 20 preceding attempts have handed in")
    parser.add_argument("--series", default="first")
    options = parser.parse_args()
    evidence = HERE / "evidence"
    runner = [sys.executable, "-B", str(HERE / "evaluate_verified.py")]
    prior = ROOT / "cases/phase8/expansion/evidence/first"
    while options.after_comparison and len(list(prior.glob("tm-*/*/result.json"))) < 20:
        time.sleep(40)
    while True:
        subprocess.run([*runner, "report", "--series", options.series], cwd=ROOT, stdout=subprocess.DEVNULL, check=True)
        report = json.loads((evidence / ("report-" + options.series + ".json")).read_bytes())
        if report["summary"]["paired_graded"] == 100:
            print("100 paired results recorded", flush=True)
            return
        pending = [r["id"] for r in report["results"] if r["environment"] in {"confirmed", "reference_count_mismatch"} and len(r["arms"]) < 2]
        if not pending:
            time.sleep(40)
            continue
        # A small batch keeps the on-disk summary current and leaves room for later environment repairs.
        print("Running", ", ".join(pending[:2]), flush=True)
        subprocess.run([*runner, "run", "--series", options.series, "--ids", *pending[:2]], cwd=ROOT, check=True)


if __name__ == "__main__":
    main()
