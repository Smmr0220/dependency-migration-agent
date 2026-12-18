"""Run or resume a migration using its recorded inputs and durable working copy."""

import json
import time
from urllib.parse import urlsplit

from ..llm import LLM
from .execution import MigrationWorker, json_bytes, publish
from .journal import NeedsReview, digest
from .repository import _git
from .run import open_migration_run


def repair_trace_tail(path):
    if not path.is_file() or not path.stat().st_size:
        return
    with path.open("r+b") as stream:
        stream.seek(-1, 2)
        if stream.read() == b"\n":
            return
        stream.seek(0)
        data = stream.read()
        start = data.rfind(b"\n") + 1
        tail = data[start:]
        try:
            json.loads(tail)
        except (ValueError, UnicodeDecodeError):
            # Keep the interrupted fragment for inspection; only complete events belong in JSONL.
            publish(path.with_suffix(f".partial-{start}"), tail)
            stream.truncate(start)
        else:
            stream.write(b"\n")


def execute_run(run, model_factory, *, resumed, budget=None):
    output = run.workspace.parent
    path = output / "trace.jsonl"
    if resumed:
        repair_trace_tail(path)
    with path.open("a" if resumed else "x", encoding="utf-8") as trace:
        try:
            if resumed and not run.journal.available():
                return finished_legacy_run(run)
            worker = MigrationWorker(run, trace, model_factory, budget)
            return worker.execute(resumed)
        except NeedsReview as exc:
            saved = run.snapshot()
            report = {"stop_reason": "needs_review", "task_id": saved["id"], "rounds": saved["rounds"], "detail": str(exc)}
            publish(output / "recovery.json", json_bytes(report))
            return report


def finished_legacy_run(run):
    saved = run.snapshot()
    directory = run.workspace.parent
    try:
        run.verify_workspace()
        report = json.loads((directory / "summary.json").read_bytes())
        patch = (directory / "candidate.patch").read_bytes()
        finished = saved["step"] in {"checks_passed", "call_limit", "baseline_failed", "no_new_evidence", "check_error",
                                     "error", "repeated_candidate", "input_budget_exceeded"}
        if (finished and report["stop_reason"] == saved["step"] and report["rounds"] == saved["rounds"]
                and report["task_id"] == saved["id"] and report["base"] == saved["task"]["commit"]
                and report["patch_sha256"] == digest(patch) and patch == _git(run.workspace, "diff", "--binary", "HEAD", "--")):
            return report
    except (OSError, ValueError, KeyError) as exc:
        raise NeedsReview(f"Older task has no verifiable completed result: {exc}") from exc
    raise NeedsReview("Older task has no edit journal for unfinished work. Keep this directory and start a new migration.")


def run_migration(task, output, max_calls, llm, *, context_window=16384, budget=None, repeatable_check=False,
                  completion_review=False):
    if max_calls < 1:
        raise ValueError("--max-calls must be positive")
    endpoint = str(llm.client.base_url) if getattr(llm, "client", None) is not None else None
    parsed = urlsplit(endpoint or "")
    settings = {"model": llm.model, "temperature": llm.extra.get("temperature"), "max_output_tokens": llm.extra.get("max_tokens"),
                "max_calls": max_calls, "repeatable_check": repeatable_check, "completion_review": completion_review, "started": time.time(),
                "context_window": budget.configured_window if budget is not None else context_window,
                "base_url": endpoint if not any((parsed.username, parsed.password, parsed.query, parsed.fragment)) else None}
    with open_migration_run(output, task=task, settings=settings) as run:
        return execute_run(run, lambda _: llm, resumed=False, budget=budget)


def resume_migration(output, model_factory):
    with open_migration_run(output, verify_on_open=False) as run:
        return execute_run(run, model_factory, resumed=True)


def model_configuration(config):
    """Persist inference options. Credentials are supplied by the process doing the work."""
    endpoint = urlsplit(config.base_url or "")
    if any((endpoint.username, endpoint.password, endpoint.query, endpoint.fragment)):
        raise ValueError("Use a model endpoint without embedded credentials or query parameters")
    return {"model": config.model, "base_url": config.base_url, "temperature": config.temperature,
            "max_output_tokens": config.max_tokens, "context_window": config.max_context_tokens}


def configured_model(config, settings, *, model_name=None, base_url=None, api_key=None):
    if model_name and settings.get("model") and model_name != settings["model"]:
        raise NeedsReview(f"Task uses model {settings['model']}, requested {model_name}")
    url = base_url or settings.get("base_url") or config.base_url
    key = api_key or config.api_key
    if not key and urlsplit(url or "").hostname in ("127.0.0.1", "localhost", "::1"):
        key = "local"
    if not key:
        raise ValueError("Configure the model API credentials for this task")
    return LLM(model=settings.get("model") or model_name or config.model, api_key=key, base_url=url,
               temperature=settings.get("temperature", config.temperature),
               max_tokens=settings.get("max_output_tokens", config.max_tokens), timeout=120)
