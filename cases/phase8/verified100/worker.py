"""Run one original metered Agent on the registered official test script."""

import importlib.util
import json
import sys
from pathlib import Path

from adapter import official_checks
from prepare import ROOT

from corecoder.migration.repository import RepositoryTask


if __name__ == "__main__":
    group, entry = sys.argv[1], Path(sys.argv[2])
    data = json.loads(entry.read_bytes())
    task = RepositoryTask.from_record(data["task"])
    metadata = json.loads((entry.parent.parent / "benchmark-input.json").read_bytes())
    spec = importlib.util.spec_from_file_location("phase8_metered_agents", ROOT / "cases/phase8/worker.py")
    original = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(original)
    with official_checks(metadata, task):
        original.attempt(group, task, entry.parent, data["model"], data["budget"])
