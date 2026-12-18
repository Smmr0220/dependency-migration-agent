"""Fetch only the original commits. Reference solutions never enter a task checkout."""

import argparse
import json
import re
import subprocess
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CACHE = ROOT / ".tmp" / "phase8"
# Screening pool, in official dataset order. Numbers are one-based JSONL row numbers.
CANDIDATES = (2, 6, 7, 19, 27, 33, 34, 45, 59, 62, 66, 70, 71, 80, 83, 85, 88, 90, 97, 100)
GUIDES = {
    "numpy": ("numpy/numpy", "v2.2.6", "doc/source/numpy_2_0_migration_guide.rst"),
    "yaml": ("yaml/pyyaml", "6.0.2", "CHANGES"),
    "marshmallow": ("marshmallow-code/marshmallow", "4.0.0", "docs/upgrading.rst"),
    "networkx": ("networkx/networkx", "networkx-3.4.2", "doc/release/migration_guide_from_2.x_to_3.0.rst"),
    "flask": ("pallets/flask", "3.0.3", "CHANGES.rst"),
}


def fetch_guide(profile, source):
    repo, tag, path = source
    dest = CACHE / "guides" / (profile + (".rst" if path.endswith(".rst") else ".txt"))
    dest.parent.mkdir(parents=True, exist_ok=True)
    with urllib.request.urlopen(f"https://raw.githubusercontent.com/{repo}/{tag}/{path}", timeout=30) as response:
        content = response.read()
    dest.write_bytes(content)
    return dest


def fetch(row):
    name, commit = row["repo_name"], row["commit_hash"]
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", name) or not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise ValueError("Invalid public GitHub repository or commit")
    repo = CACHE / "repos" / name.replace("/", "__")
    repo.mkdir(parents=True, exist_ok=True)
    git = ["git", "-C", str(repo)]
    subprocess.run([*git, "init", "-q"], check=True)
    if subprocess.run([*git, "cat-file", "-e", commit], capture_output=True, check=False).returncode:
        subprocess.run(
            [
                *git,
                "-c",
                "http.version=HTTP/1.1",
                "fetch",
                "--quiet",
                "--no-tags",
                "--depth=1",
                f"https://github.com/{name}.git",
                commit,
            ],
            check=True,
            timeout=180,
        )
    subprocess.run([*git, "checkout", "-q", "--detach", commit], check=True)
    return name


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dataset", type=Path)
    parser.add_argument("--guides", action="store_true")
    args = parser.parse_args()
    rows = [json.loads(line) for line in args.dataset.read_text().splitlines()]
    if args.guides:
        for profile, spec in GUIDES.items():
            try:
                print(fetch_guide(profile, spec), flush=True)
            except OSError as exc:
                print(profile, str(exc), flush=True)
        raise SystemExit
    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = {i: pool.submit(fetch, rows[i - 1]) for i in CANDIDATES}
        for i, future in futures.items():
            try:
                print(i, future.result(), flush=True)
            except (OSError, subprocess.SubprocessError) as exc:
                print(i, str(exc), flush=True)
