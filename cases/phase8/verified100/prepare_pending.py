"""Prepare each newly downloaded environment and validate the reference on a separate copy."""

import json
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait

from calibrate_environment import control
from environment import EVIDENCE, preflight
from packages import BUILD_TOOLS, STORE, requirements
from prepare import DATA, rows


def available(pin):
    record = STORE / "records" / (pin + ".json")
    try:
        return json.loads(record.read_bytes())["status"] == "fetched"
    except (FileNotFoundError, json.JSONDecodeError):
        return False


def prepare(row, reference):
    path = EVIDENCE / "target" / (row["id"] + ".json")
    observed = json.loads(path.read_bytes()) if path.exists() else preflight(row)
    if observed["status"] == "target_failed" and not (EVIDENCE / "controls" / (row["id"] + ".json")).exists():
        control((row, reference))


if __name__ == "__main__":
    items = rows()
    references = {r["id"]: json.loads(line)["gold_patch"].encode()
                  for r, line in zip(items, DATA.read_bytes().splitlines(), strict=True)}
    waiting = {r["id"]: r for r in items}
    active = set()
    with ThreadPoolExecutor(max_workers=3) as pool:
        while waiting or active:
            receipts = {pin: available(pin) for r in waiting.values() for pin in [*BUILD_TOOLS, *requirements(r)]}
            for label, row in list(waiting.items()):
                if len(active) == 3:
                    break
                if not all(receipts[pin] for pin in [*BUILD_TOOLS, *requirements(row)]):
                    continue
                active.add(pool.submit(prepare, row, references[label]))
                del waiting[label]
            if active:
                done, active = wait(active, timeout=30, return_when=FIRST_COMPLETED)
                for job in done:
                    job.result()
            elif waiting:
                time.sleep(30)
