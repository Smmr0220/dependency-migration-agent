"""Fetch the official CPython 3.12 Linux target locks to the data disk without executing packages."""

import argparse
import json
import re
import shutil
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from hashlib import file_digest
from pathlib import Path
from tempfile import NamedTemporaryFile

from packaging.tags import compatible_tags, cpython_tags, platform_tags
from packaging.utils import canonicalize_name, parse_wheel_filename

from prepare import BASE, rows, save

STORE = BASE / "packages"
WHEELS = STORE / "files"
BUILD_TOOLS = ("setuptools==80.9.0", "wheel==0.45.1", "packaging==25.0", "pip==25.2")
PLATFORMS = list(platform_tags())
TAGS = dict.fromkeys([*cpython_tags((3, 12), ["cp312"], PLATFORMS), *compatible_tags((3, 12), "cp312", PLATFORMS)])
RANK = {tag: i for i, tag in enumerate(TAGS)}


def requirements(row):
    pins = []
    for line in row["assets"]["dependency_versions"].splitlines():
        line = line.strip()
        if not line or line.startswith("#") or line == "-e /work" or line.endswith(" @ file:///work"):
            continue
        match = re.fullmatch(r"([A-Za-z0-9_.-]+)==([A-Za-z0-9._+!-]+)", line)
        if not match:
            raise ValueError(f"Unexpected package lock for {row['id']}: {line}")
        pins.append(canonicalize_name(match[1]) + "==" + match[2])
    return pins


def pick(items):
    choices = []
    for item in items:
        name = item["filename"]
        if Path(name).name != name or not item["url"].startswith("https://files.pythonhosted.org/"):
            continue
        if item["packagetype"] == "bdist_wheel":
            _, _, _, tags = parse_wheel_filename(name)
            ranks = [RANK[t] for t in tags if t in RANK]
            if ranks:
                choices.append((min(ranks), name, item))
        elif item["packagetype"] == "sdist":
            choices.append((len(RANK) + 1, name, item))
    if not choices:
        raise ValueError("No published Linux CPython 3.12 wheel or source archive")
    return min(choices, key=lambda choice: choice[:2])[2]


def fetch(pin):
    name, version = pin.split("==")
    receipt = STORE / "records" / (pin + ".json")
    if receipt.is_file():
        previous = json.loads(receipt.read_bytes())
        if previous["status"] == "fetched" and (WHEELS / previous["filename"]).is_file():
            return previous
    for attempt in range(3):
        try:
            with urllib.request.urlopen(f"https://pypi.org/pypi/{name}/{version}/json", timeout=30) as response:
                item = pick(json.load(response)["urls"])
            expected = item["digests"]["sha256"]
            dest = WHEELS / item["filename"]
            with NamedTemporaryFile(dir=WHEELS, prefix=".download-", delete=True) as tmp:
                with urllib.request.urlopen(item["url"], timeout=90) as response:
                    shutil.copyfileobj(response, tmp, length=1024 * 1024)
                tmp.flush()
                tmp.seek(0)
                if file_digest(tmp, "sha256").hexdigest() != expected:
                    raise ValueError("Download checksum mismatch for " + pin)
                # Link the verified archive without reading it into memory or running its build hooks.
                if not dest.exists():
                    dest.hardlink_to(tmp.name)
            result = dict(status="fetched", pin=pin, filename=dest.name, sha256=expected, size=dest.stat().st_size,
                          format=item["packagetype"])
            break
        except (OSError, ValueError) as error:
            result = dict(status="download_error", pin=pin, detail=str(error))
            if attempt < 2:
                time.sleep(1 + attempt)
    save(receipt, result)
    if result["status"] != "fetched":
        print(pin, result["detail"], flush=True)
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ids", nargs="+")
    args = parser.parse_args()
    items = [row for row in rows() if not args.ids or row["id"] in args.ids]
    # Start with packages needed by the earliest official rows so screened tasks become available progressively.
    pins = dict.fromkeys([*BUILD_TOOLS, *(pin for row in items for pin in requirements(row))])
    WHEELS.mkdir(parents=True, exist_ok=True)
    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(fetch, pins))
    print(f"{sum(r['status']=='fetched' for r in results)} / {len(results)} distributions fetched", flush=True)
