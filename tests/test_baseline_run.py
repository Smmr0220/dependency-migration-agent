"""Budget and evidence regressions for the formal generic baseline."""

import json
import sys
import time
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

import pytest


@pytest.fixture
def runner(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "cases"))
    import run_baseline

    return run_baseline


def test_summary_and_agent_share_one_submission_limit(runner, tmp_path, monkeypatch):
    from baseline_worker import CallLimit, Journal, MeasuredLLM

    from corecoder.context import ContextManager

    path = tmp_path / "trace.jsonl"
    recorder = Journal(path, time.monotonic())
    llm = MeasuredLLM({"max_model_calls_per_task": 2, "temperature": 0, "max_output_tokens_per_call": 128}, recorder)
    submitted = []

    def completion(**params):
        submitted.append(params)
        choice = SimpleNamespace(delta=SimpleNamespace(content="ok"), finish_reason="stop")
        return iter([SimpleNamespace(choices=[choice], usage=SimpleNamespace(prompt_tokens=9, completion_tokens=2))])

    monkeypatch.setattr(llm.client.chat.completions, "create", completion)
    messages = [{"role": "user", "content": "probe"}]
    assert llm.chat(messages, tools=[{}]).content == "ok"
    assert ContextManager()._get_summary(messages, llm) == "ok"
    with pytest.raises(CallLimit):
        llm.chat(messages, tools=[{}])
    recorder.file.close()
    events, partial = runner.read_events(path)
    metrics = runner.measurements(events)
    assert partial == 0 and len(submitted) == metrics["model_requests"] == 2
    assert metrics["requests_by_purpose"] == {"agent": 1, "context_summary": 1}
    assert (metrics["reported_prompt_tokens"], metrics["reported_completion_tokens"]) == (18, 4)


def test_missing_stream_usage_and_partial_record_are_not_fabricated(runner, tmp_path):
    trace = tmp_path / "trace.jsonl"
    with trace.open("wb") as file:
        file.write(b'{"event":"model_request","call":1,"purpose":"agent"}\n')
        file.write(b'{"event":"model_response","call":1,"usage":null}\n')
        file.write(b'{"event":"model_request","call":2,"purpose":"agent"}\n{"unfin')
    events, partial = runner.read_events(trace)
    metrics = runner.measurements(events)
    assert partial == len(b'{"unfin') and trace.read_bytes().endswith(b"\n")
    assert metrics["model_responses"] == 1 and metrics["requests_without_usage"] == 2
    assert metrics["reported_completion_tokens"] == 0


def test_timed_out_worker_patch_is_independently_replayed(runner, tmp_path, monkeypatch):
    if not runner.TARGET_PYTHON.is_file() or not (runner.CACHE / runner.PUBLIC_CASE / "source/.git").is_dir():
        pytest.skip("Prepare the registered GeoJSON development cache")
    standin = tmp_path / "offline_worker.py"
    standin.write_text(
        "from pathlib import Path\nimport sys,time\n"
        "p = Path('geojson_pydantic/features.py')\np.write_bytes(p.read_bytes() + b'\\n# offline budget probe\\n')\n"
        'Path(sys.argv[1]).write_text(\'{"event":"model_request","call":1,"purpose":"agent"}\\n\')\n'
        "time.sleep(60)\n",
        encoding="utf-8",
    )
    supervise = runner.supervise

    def short_run(command, checkout, deadline):
        return supervise([sys.executable, str(standin), command[-2]], checkout, time.monotonic() + 1)

    monkeypatch.setattr(runner, "supervise", short_run)
    output = tmp_path / "run"
    assert runner.run(output) == 1
    summary = json.loads((output / "summary.json").read_text())
    verdict = json.loads((output / "verdict.json").read_text())
    patch = (output / "candidate.patch").read_bytes()
    assert b"+# offline budget probe" in patch
    assert summary["stop_reason"] == "wall_limit" and summary["requests_without_usage"] == 1
    assert verdict["patch_sha256"] == summary["patch_sha256"] == sha256(patch).hexdigest()
    assert (verdict["changed_files"], verdict["status"], verdict["stage"], verdict["tests_run"]) == (
        ["geojson_pydantic/features.py"],
        "failed",
        "import",
        0,
    )
    with pytest.raises(FileExistsError):
        runner.run(output)
