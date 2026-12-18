"""Reproduce original upstream tests before exposing held-out tasks to any model."""

import argparse
import json
import os
import re
import subprocess
import tempfile
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from pathlib import Path

from fetch_sources import CACHE, CANDIDATES

HERE = Path(__file__).resolve().parent
DATA = CACHE.parent / "phase8-verified.jsonl"
# Public subject of each test file. Limit each job to existing offline behavior in production code.
RECIPES = {
    2: ("numpy", "insurapy", "Keep mortality-table ages, rates and survival probabilities correct.", ["tests/test_mortality.py"]),
    6: (
        "numpy",
        "pyswarms",
        "Keep particle boundary handling and swarm generation working.",
        ["tests/backend/test_handlers.py", "tests/backend/test_generators.py"],
    ),
    7: (
        "openpyxl",
        "pyxl2json/pyxl2json.py",
        "Preserve conversion of spreadsheet headers and cell data to JSON.",
        ["pyxl2json/tests/test_pyxl2json.py"],
    ),
    19: (
        "yaml",
        "config_pkg",
        "Preserve loading and merging ordinary YAML configurations, defaults and invalid-input handling.",
        ["tests/test_api.py"],
    ),
    27: (
        "networkx",
        "choix",
        "Preserve network-choice likelihood and model fitting, and the existing ranking utilities.",
        ["tests/test_utils.py", "tests/test_mm.py"],
    ),
    34: (
        "marshmallow",
        "rest_marshmallow",
        "Keep REST serialization, nested values, deserialization and validation behavior.",
        ["tests/test_marshmallow.py"],
    ),
    62: ("numpy", "routely", "Preserve route coordinates, distances and geometry transformations.", ["tests/routely_test.py"]),
    66: (
        "marshmallow",
        "marshmallow_dataclass",
        "Preserve schema creation, nested dataclass round trips and custom fields.",
        [
            "tests/test_class_schema.py",
            "tests/test_city_building_examples.py",
            "tests/test_attribute_copy.py",
            "tests/test_post_load.py",
        ],
    ),
    70: (
        "yaml",
        "eliza",
        "Preserve local YAML configuration loading, including empty files, merging and defaults.",
        [
            "test/test_config.py::TestConfig::" + s
            for s in (
                "test_load_config",
                "test_load_multiple_configs",
                "test_load_multiple_configs_with_empty_files",
                "test_load_config_fill_with_defaults",
            )
        ],
    ),
    71: (
        "rice",
        "rice/serializer.py",
        "Preserve serialization of ordinary, nested, list and enum-valued objects.",
        ["rice/test/test.py"],
    ),
    80: ("numpy", "h5py_like", "Preserve shape and slice handling for HDF5-like datasets.", ["tests/test_shape_utils.py"]),
    83: (
        "numpy",
        "pydistinct/stats_estimators.py",
        "Preserve the distinct-count estimators and sampling statistics.",
        ["pydistinct/test.py"],
    ),
    85: (
        "yaml",
        "yact",
        "Preserve reading, updating and refreshing ordinary YAML configuration data.",
        [
            "tests/test_yact.py::test_yact::" + s
            for s in ("test_from_file", "test_set", "test_get", "test_remove", "test_refresh")
        ],
    ),
    90: (
        "numpy",
        "fatpack/endurance.py",
        "Preserve fatigue cycle counting, stress ranges and endurance calculations.",
        ["fatpack/test.py"],
    ),
    97: (
        "flask",
        "flask_language.py",
        "Preserve the default language and per-request changes for allowed and disallowed languages.",
        ["tests/test_language.py"],
    ),
}
DEFERRED = {
    33: "separate pyee/websocket environment, initial fetch failed",
    45: "additional legacy image/PDF helper stack",
    59: "additional Falcon and Swagger stack",
    88: "additional Google Pub/Sub client stack",
    100: "async HTTP server, additional kua and ASGI stack",
}
PYTEST = [
    "-m",
    "pytest",
    "-v",
    "--color=no",
    "--tb=short",
    "--disable-warnings",
    "-p",
    "no:cacheprovider",
    "-o",
    "addopts=",
    "-o",
    "console_output_style=classic",
]


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n")


def outcomes(output):
    return dict(re.findall(r"^(\S+::[^\n]+?)\s+(PASSED|FAILED|ERROR|SKIPPED|XPASS|XFAIL)(?:\s|$)", output, re.MULTILINE))


def test_env(root):
    return {
        "PATH": os.defpath,
        "HOME": str(root),
        "LANG": "C.UTF-8",
        "PYTHONPATH": os.pathsep.join(map(str, (root, root / "src"))),
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONNOUSERSITE": "1",
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
        "OPENBLAS_NUM_THREADS": "1",
        "OMP_NUM_THREADS": "1",
        "MPLBACKEND": "Agg",
    }


def run_suite(python, root, selectors):
    proc = subprocess.run(
        [python, *PYTEST, *selectors],
        cwd=root,
        env=test_env(root),
        check=False,
        capture_output=True,
        timeout=90,
        text=True,
        errors="replace",
    )
    output = proc.stdout + proc.stderr
    return {"returncode": proc.returncode, "cases": outcomes(output), "output": output}


def preflight(i, row, output):
    profile, editable, goal, tests = RECIPES[i]
    repo = CACHE / "repos" / row["repo_name"].replace("/", "__")
    record = {
        "row": i,
        "repo": row["repo_name"],
        "commit": row["commit_hash"],
        "difficulty": row["difficulty"],
        "profile": profile,
        "editable": editable,
        "goal": goal,
        "selectors": tests,
    }
    try:
        for side in ("old", "target"):
            with tempfile.TemporaryDirectory(prefix="stage8-screen-") as scratch:
                source = Path(scratch) / "source"
                subprocess.run(["git", "clone", "-q", "--local", "--", repo, source], capture_output=True, check=True)
                assert (
                    subprocess.check_output(["git", "-C", source, "rev-parse", "HEAD"], text=True).strip() == row["commit_hash"]
                )
                result = run_suite(CACHE / "envs" / profile / side / "bin/python", source, tests)
                write(output / f"{i:03d}-{side}.json", result)
                record[side] = {"returncode": result["returncode"], "cases": result["cases"]}
        old, new = record["old"], record["target"]
        ids = sorted(old["cases"])
        if old["returncode"] or len(ids) < 2 or set(old["cases"].values()) != {"PASSED"}:
            record["status"] = "old_suite_not_all_green"
        elif new["returncode"] not in (1, 2):
            record["status"] = "no_reproduced_upgrade_failure"
        else:
            failed = [x for x in ids if new["cases"].get(x) != "PASSED"]
            if not failed:
                record["status"] = "no_eligible_failing_test"
            else:
                # Collection of one module may abort a whole suite. Check the proposed public
                # example on its own so the Agent starts with an observable target failure.
                with tempfile.TemporaryDirectory(prefix="stage8-public-") as scratch:
                    source = Path(scratch) / "source"
                    subprocess.run(["git", "clone", "-q", "--local", "--", repo, source], capture_output=True, check=True)
                    public = None
                    for node in failed:
                        target = run_suite(CACHE / "envs" / profile / "target/bin/python", source, [node])
                        if target["returncode"] == 0:
                            continue
                        old_one = run_suite(CACHE / "envs" / profile / "old/bin/python", source, [node])
                        if old_one["returncode"] == 0 and old_one["cases"] == {node: "PASSED"}:
                            public = node
                            write(output / f"{i:03d}-public.json", {"old": old_one, "target": target})
                            break
                if public:
                    record.update(status="eligible", public=[public], hidden=[x for x in ids if x != public])
                else:
                    record["status"] = "isolated_public_failure_not_reproduced"
    except (OSError, subprocess.SubprocessError, AssertionError) as exc:
        record.update(status="setup_error", detail=str(exc))
    return record


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=CACHE / "screen")
    args = parser.parse_args()
    rows = [json.loads(line) for line in DATA.read_text().splitlines()]
    with ThreadPoolExecutor(max_workers=4) as pool:
        jobs = [pool.submit(preflight, i, rows[i - 1], args.output) for i in RECIPES]
        screened = [job.result() for job in jobs]
    index = {r["row"]: r for r in screened}
    records = [
        index.get(
            i,
            {
                "row": i,
                "repo": r["repo_name"],
                "difficulty": r["difficulty"],
                "status": "not_screened",
                "detail": DEFERRED.get(i, "outside the selected offline package and test scopes"),
            },
        )
        for i, r in enumerate(rows, 1)
    ]
    write(
        args.output / "screen.json",
        {"dataset_sha256": sha256(DATA.read_bytes()).hexdigest(), "pool": CANDIDATES, "rows": records},
    )
    for r in screened:
        print(r["row"], r["repo"], r["status"], len(r.get("old", {}).get("cases", {})), r.get("public", ""), flush=True)
