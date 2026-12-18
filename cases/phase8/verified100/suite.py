"""Execute and count the official test script, shared by screening and independent scoring."""

import os
import re
import signal
import subprocess
from tempfile import TemporaryFile

from prepare import BASE

# Matches CONTAINER_TIMEOUT_SEC in the authors' agents/src/main/solve_openai.py.
SUITE_TIMEOUT = 600

PACKAGE_ENV = {
    "PATH": os.defpath, "LANG": "C.UTF-8", "PYTHONNOUSERSITE": "1", "PYTHONDONTWRITEBYTECODE": "1",
    "PIP_NO_INDEX": "1", "PIP_DISABLE_PIP_VERSION_CHECK": "1",
    "UV_OFFLINE": "1", "UV_LINK_MODE": "hardlink", "OPENBLAS_NUM_THREADS": "1", "OMP_NUM_THREADS": "1",
}


def test_env(python, work):
    # The original repositories occasionally put their Python packages in src/ or another named subdirectory.
    paths = [work, work / "src"]
    return PACKAGE_ENV | {"PATH": os.pathsep.join((str(python.parent), os.defpath)), "VIRTUAL_ENV": str(python.parent.parent),
                          "HOME": str(work), "PYTHONPATH": os.pathsep.join(str(p) for p in paths if p.is_dir()),
                          "MPLBACKEND": "Agg"}


def test_outcome(row, text, returncode):
    if row["test_type"] == "unittest":
        ran = re.findall(r"(?m)^Ran (\d+) tests? in ", text)
        count = int(ran[-1]) if ran else 0
        clean = bool(re.search(r"(?m)^OK(?: \([^\n]*\))?\s*$", text))
    else:
        # The last pytest summary gives the final counts even when the script produced build warnings.
        summary = next((line for line in reversed(text.splitlines()) if re.search(r"\d+ (?:passed|failed|errors?|skipped|xfailed|xpassed)\b", line)), "")
        count = sum(int(n) for n in re.findall(r"(\d+) (?:passed|failed|errors?|skipped|xfailed|xpassed)\b", summary))
        clean = bool(re.search(r"\d+ passed\b", summary))
    return {"returncode": returncode, "reported_tests": count, "passed": returncode == 0 and clean and count > 0}


def official_test(row, work):
    python = BASE / "target" / row["id"] / "bin/python"
    command = ["/bin/bash", str(work / f"test_{row['slug']}.sh")]
    with TemporaryFile() as output, subprocess.Popen(command, cwd=work, env=test_env(python, work),
                                                      stdout=output, stderr=subprocess.STDOUT, start_new_session=True) as process:
        timed_out = False
        try:
            code = process.wait(timeout=SUITE_TIMEOUT)
        except subprocess.TimeoutExpired:
            timed_out = True
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            code = process.wait()
        output.seek(0)
        text = output.read().decode(errors="replace")
    return test_outcome(row, text, code) | {"output": text, "timed_out": timed_out}


