"""Resume large official PyPI downloads by byte range and verify the whole archive."""

import argparse
import json
import os
import shutil
import time
from concurrent.futures import ThreadPoolExecutor
from hashlib import file_digest
from urllib.request import ProxyHandler, Request, build_opener

from packages import STORE, WHEELS, pick, requirements
from prepare import rows, save


def matches(path, size, digest):
    if not path.is_file() or path.stat().st_size != size:
        return False
    with path.open("rb") as file:
        return file_digest(file, "sha256").hexdigest() == digest


def download(pin):
    receipt = STORE / "records" / (pin + ".json")
    if receipt.exists():
        saved = json.loads(receipt.read_bytes())
        if saved["status"] == "fetched" and matches(WHEELS / saved["filename"], saved["size"], saved["sha256"]):
            return
    name, version = pin.split("==")
    # Only public PyPI metadata and files.pythonhosted.org links accepted by packages.pick are fetched.
    opener = build_opener(ProxyHandler({}))
    with opener.open(f"https://pypi.org/pypi/{name}/{version}/json", timeout=40) as response:
        item = pick(json.load(response)["urls"])
    archive = WHEELS / item["filename"]
    digest, size = item["digests"]["sha256"], item["size"]
    work = STORE / "ranges" / digest
    work.mkdir(parents=True, exist_ok=True)
    WHEELS.mkdir(parents=True, exist_ok=True)
    block = 8 * 1024 * 1024

    def fetch(start):
        end = min(size, start + block) - 1
        chunk = work / str(start)
        if chunk.is_file() and chunk.stat().st_size == end - start + 1:
            return chunk
        request = Request(item["url"], headers={"Range": f"bytes={start}-{end}", "Accept-Encoding": "identity"})
        for attempt in range(4):
            try:
                with opener.open(request, timeout=90) as src, chunk.with_suffix(".part").open("wb") as out:
                    if src.status != 206 or src.headers.get("Content-Range") != f"bytes {start}-{end}/{size}":
                        raise ValueError("Incorrect byte range for " + pin)
                    shutil.copyfileobj(src, out, length=1024 * 1024)
                if chunk.with_suffix(".part").stat().st_size != end - start + 1:
                    raise ValueError("Incomplete byte range for " + pin)
                chunk.with_suffix(".part").replace(chunk)
                return chunk
            except (OSError, ValueError):
                if attempt == 3:
                    raise
                time.sleep(attempt + 1)

    if not matches(archive, size, digest):
        print("Fetching", pin, size, flush=True)
        with ThreadPoolExecutor(max_workers=4) as pool, (work / "assembled").open("wb") as out:
            for chunk in pool.map(fetch, range(0, size, block)):
                with chunk.open("rb") as src:
                    shutil.copyfileobj(src, out)
        if not matches(work / "assembled", size, digest):
            raise ValueError("Archive SHA-256 mismatch for " + pin)
        os.replace(work / "assembled", archive)
    verified = dict(status="fetched", pin=pin, filename=archive.name, sha256=digest, size=size, format=item["packagetype"])
    temp = receipt.with_suffix(".verified")
    save(temp, verified)
    temp.replace(receipt)
    print("Verified", pin, size, flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("pins", nargs="+")
    args = parser.parse_args()
    published = {pin for row in rows() for pin in requirements(row)}
    if not set(args.pins) <= published:
        parser.error("Expected a pin from the official target lock")
    for pin in dict.fromkeys(args.pins):
        download(pin)
