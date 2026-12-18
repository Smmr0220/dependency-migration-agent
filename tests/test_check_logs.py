"""Public check archives must return only their own saved bytes, including after a recheck."""

import io
import json
import os
import subprocess
import sys
from functools import partial
from hashlib import sha256
from pathlib import Path

import pytest

from corecoder.tools.read_check_log import CheckLogs
from corecoder.tools.run_public_checks import _run_command


def save(logs, data, patch=b""):
    return logs.capture(io.BytesIO(data), len(data), environment="target", patch_sha256=sha256(patch).hexdigest())


def test_quota_keeps_whole_original_lines_and_reports_loss(tmp_path):
    logs = CheckLogs(tmp_path / "logs", per_check_bytes=10, total_bytes=13)
    check = save(logs, "早\r\n末行太长\n".encode())
    assert check["readable_lines"] == [1, 1]
    assert check["omitted_bytes"] == len("末行太长\n".encode())
    assert logs.execute(check["check_id"], 1, 1).partition("\n")[2] == "早\r\n"
    other = save(logs, b"one\ntwo\nthree\n", b"new")
    assert other["omitted_bytes"] == 6 and other["readable_lines"] == [1, 2]
    exhausted = save(logs, b"another output\n")
    assert exhausted["readable_lines"] == [] and exhausted["omitted_bytes"] == 15
    header = logs.execute(check["check_id"], 1, 1).splitlines()[0]
    assert check["patch_sha256"] in header and other["patch_sha256"] not in header
    assert sum(path.stat().st_size for path in logs.directory.iterdir()) == 13
    for start, end in ((1, 2), (0, 1), (1, True), (2, 1)):
        with pytest.raises(ValueError, match="readable_lines=.*omitted_bytes="):
            logs.execute(check["check_id"], start, end)
    for unknown in ("../private", "check-9999", str(logs.directory / "check-0001.log")):
        with pytest.raises(ValueError, match="Unknown check_id for this task"):
            logs.execute(unknown, 1, 1)
    separate = CheckLogs(tmp_path / "separate")
    with pytest.raises(ValueError, match="Unknown check_id for this task"):
        separate.execute(check["check_id"], 1, 1)
    (logs.directory / (check["check_id"] + ".log")).write_bytes(b"wrong")
    with pytest.raises(ValueError, match="changed since"):
        logs.execute(check["check_id"], 1, 1)


def test_no_traceback_can_still_read_and_page_original_output(tmp_path):
    logs = CheckLogs(tmp_path / "logs")
    long_line = "远" * (logs.page_chars + 1)
    check = save(logs, ("检查已经开始\r\n" + long_line).encode())
    assert check["exception_line"] is None and check["diagnostic_lines"] == [1, 2]
    header, _, first = logs.execute(check["check_id"], 2, 2).partition("\n")
    assert f"next_char_offset={logs.page_chars}" in header
    header, _, last = logs.execute(check["check_id"], 2, 2, char_offset=logs.page_chars).partition("\n")
    assert "next_char_offset" not in header and first + last == long_line
    with pytest.raises(ValueError, match="char_offset"):
        logs.execute(check["check_id"], 2, 2, char_offset=len(long_line))
    empty = save(logs, b"")
    assert empty["readable_lines"] == empty["diagnostic_lines"] == [] and empty["omitted_bytes"] == 0
    invalid = save(logs, b"bad \xff\n")
    assert logs.read_lines(invalid["check_id"], 1, 1) == b"bad \xff\n"
    assert "invalid UTF-8" in logs.execute(invalid["check_id"], 1, 1)


def test_timeout_and_legacy_report_keep_their_meaning(tmp_path):
    logs = CheckLogs(tmp_path / "logs")
    command = [sys.executable, "-c", "import sys,time; print('started', file=sys.stderr, flush=True); time.sleep(15)"]
    capture = partial(logs.capture, environment="target", patch_sha256=sha256(b"").hexdigest())
    result = _run_command(command, tmp_path, os.environ.copy(), 1, save_log=capture)
    assert result["status"] == "timeout" and result["output"] == "started\n"
    assert logs.read_lines(result["check_log"]["check_id"], 1, 1) == b"started\n"
    legacy = _run_command([sys.executable, "-c", "print('ok')"], tmp_path, os.environ.copy(), 5)
    assert legacy == {"status": "passed", "returncode": 0, "output": "ok\n", "omitted_output_bytes": 0}


def test_registered_long_fixture_reaches_the_next_model_request(tmp_path):
    root = Path(__file__).resolve().parents[1]
    cache = root / ".tmp/geojson-pydantic"
    if not all((cache / path).exists() for path in ("source", "v1/bin/python", "v2/bin/python")):
        pytest.skip("The 5.1 end-to-end fixture uses the prepared GeoJSON checkout and both Python environments")
    output = tmp_path / "run"
    subprocess.run([sys.executable, root / "tests/replay/context/verify_log_read.py", "--output", output], check=True)
    report = json.loads((output / "summary.json").read_text())
    assert report["rounds"] == 2 and report["model"] == "scripted-log-reader"
