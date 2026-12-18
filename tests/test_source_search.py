"""Checks for the source boundary and the search-to-read learning exercise."""

import json
import subprocess
from pathlib import Path

import pytest

from corecoder.tools.scoped_source import CheckoutSources, SourceGrepTool, SourceReadTool


@pytest.fixture
def source_tools(tmp_path):
    checkout = tmp_path.resolve()
    subprocess.run(["git", "init", "-q", checkout], check=True)
    (checkout / "src").mkdir()
    names = ["src/model.py", "src/notes.md", "outside.py", "src/untracked.py"]
    for name in names:
        (checkout / name).write_text("needle\n")
    subprocess.run(["git", "-C", checkout, "add", "--", *names[:3]], check=True)
    sources = CheckoutSources(checkout, "src")
    return checkout, SourceGrepTool(sources), SourceReadTool(sources)


def test_search_and_read_share_the_registered_files(source_tools):
    checkout, search, read = source_tools
    assert search.execute("needle") == f"{checkout / 'src/model.py'}:1: needle"
    assert search.execute("missing") == "No matches found."
    assert read.execute("src/model.py") == "1\tneedle"
    for name in ("src/notes.md", "outside.py", "src/untracked.py"):
        assert read.execute(name).startswith("Read denied")


def test_replaced_source_is_rechecked_before_access(source_tools):
    checkout, search, read = source_tools
    model = checkout / "src/model.py"
    model.unlink()
    try:
        model.symlink_to(checkout / "outside.py")
    except OSError as exc:
        pytest.skip(f"Symlink creation is unavailable: {exc}")
    assert search.execute("needle") == "No matches found."
    assert read.execute(str(model)).startswith("Read denied")


def test_parallel_requests_do_not_count_as_a_followup(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "cases"))
    from trace_import import IMPORT_LINE, PREVIOUS_LINE, SOURCE, searched_then_read

    grep = {"id": "s", "function": {"name": "grep", "arguments": '{"pattern":"GenericModel"}'}}
    read = {"id": "r", "function": {"name": "read_file", "arguments": json.dumps({"file_path": str(SOURCE)})}}
    hit = {"role": "tool", "tool_call_id": "s", "content": f"{tmp_path / SOURCE}:6: {IMPORT_LINE}"}
    lines = {"role": "tool", "tool_call_id": "r", "content": f"5\t{PREVIOUS_LINE}\n6\t{IMPORT_LINE}"}
    separate = [{"role": "assistant", "tool_calls": [grep]}, hit, {"role": "assistant", "tool_calls": [read]}, lines]
    parallel = [{"role": "assistant", "tool_calls": [grep, read]}, hit, lines]

    assert searched_then_read(separate, tmp_path)
    assert not searched_then_read(parallel, tmp_path)
