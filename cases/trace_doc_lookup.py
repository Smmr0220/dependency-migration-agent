"""Run or replay the GeoJSON exercise in which Qwen looks up the first public failure."""

import argparse
import json
import sys
import tempfile
import time
from hashlib import sha256
from pathlib import Path

from baseline_worker import ENDPOINT, MODEL, CallLimit, Journal, MeasuredLLM, ObservedAgent
from public_checks import PUBLIC_CASE, RunPublicChecks
from run_baseline import read_events, supervise
from verify import CACHE, CASES, REGISTRY, git, prepare_checkout

from corecoder.migration.docs import GUIDE_SHA256
from corecoder.tools.scoped_source import CheckoutSources, SourceGrepTool, SourceReadTool
from corecoder.tools.search_migration_docs import SearchMigrationDocs

QUESTION = (
    "请在这个 GeoJSON 工作副本运行公开检查，针对第一个错误查找目标版本的官方迁移依据，"
    "并说明下一步要核对哪处业务源码。请根据实际报错自己选择查询词。"
    "最后用中文简述错误、用到的片段编号和原文支持的结论。如果证据不足，请说明还缺什么。"
)


def worker(trace: Path, started: float) -> int:
    journal = Journal(trace, started)
    try:
        registry = json.loads(REGISTRY.read_text(encoding="utf-8"))
        case = registry["cases"][PUBLIC_CASE]
        version = registry["environments"]["v2"]["pydantic"]
        budget = registry["comparison"]["model_groups"]
        sources = CheckoutSources(Path.cwd(), case["editable"])
        tools = [
            RunPublicChecks(Path.cwd(), PUBLIC_CASE, registry),
            SearchMigrationDocs(version),
            SourceGrepTool(sources),
            SourceReadTool(sources),
        ]
        llm = MeasuredLLM(budget, journal)
        agent = ObservedAgent(llm, journal, tools=tools, max_rounds=llm.limit, max_context_tokens=budget["context_tokens"])
        journal.emit(
            "session",
            case=PUBLIC_CASE,
            base=case["commit"],
            target_version=version,
            guide_sha256=GUIDE_SHA256,
            endpoint=ENDPOINT,
            model=MODEL,
            budget=budget,
            question=QUESTION,
            system=agent._full_messages()[0]["content"],
            tools=agent._tool_schemas(),
        )
        served = next((model for model in llm.client.models.list(timeout=10).data if model.id == MODEL), None)
        if served is None or getattr(served, "max_model_len", None) != budget["context_tokens"]:
            raise ValueError("Local model ID or context window differs from the registered configuration")
        journal.emit("model_available", model=served.id, context_tokens=served.max_model_len)
        agent.chat(QUESTION)
        final = agent.messages[-1]
        reason = (
            "model_final" if final["role"] == "assistant" and final.get("content") and not final.get("tool_calls") else "no_final"
        )
        journal.emit("worker_stop", reason=reason)
    except CallLimit:
        journal.emit("worker_stop", reason="call_limit")
    except Exception as exc:  # noqa: BLE001 -- preserve the actual failure in this worker's journal.
        journal.emit("worker_stop", reason="worker_error", error=f"{type(exc).__name__}: {exc}")
        return 2
    finally:
        journal.file.close()
    return 0


def review(events: list[dict]) -> bool:
    """Show actual model choices. Count a handoff only when the later request included the full result."""
    version = next((e["target_version"] for e in events if e["event"] == "session"), None)
    requests = {e["call"]: e["tool_inputs"] for e in events if e["event"] == "model_request" and e["purpose"] == "agent"}
    requested_tools = {}
    observed_failures = {}
    lookups_after_failure = {}
    received = False
    finished = False
    clean_exit = False
    for event in events:
        kind = event["event"]
        if kind == "model_response" and event["call"] in requests:
            inputs = requests[event["call"]]
            if any(inputs.get(key) == digest for key, digest in lookups_after_failure.items()):
                received = True
            message = event["message"]
            for call in message.get("tool_calls", []):
                function = call["function"]
                requested_tools[event["call"], call["id"]] = function["name"]
                print(f"Qwen → {function['name']} {function['arguments']}")
            if message.get("content") and not message.get("tool_calls"):
                print(f"Qwen → {message['content']}")
        elif kind == "tool_result" and event["name"] in {RunPublicChecks.name, SearchMigrationDocs.name}:
            if requested_tools.get((event["call"], event["tool_id"])) != event["name"]:
                print(f"工具返回缺少对应的模型调用  {event['tool_id']}")
                continue
            raw = event["result"]
            try:
                data = json.loads(raw)
            except ValueError:
                print(f"工具 → {raw}")
                continue
            digest = sha256(raw.encode()).hexdigest()
            if event["name"] == RunPublicChecks.name:
                print(f"公开检查 → {data['status']} / {data['stage']} / 实际运行 {data['tests_run']} 条")
                if data.get("detail"):
                    print(data["detail"].splitlines()[-1])
                if data["status"] == "failed" and data.get("detail"):
                    observed_failures[event["tool_id"]] = digest
            else:
                sections = data["sections"]
                print(f"文档工具 → {data['target_version']}，返回 {len(sections)} 段")
                for section in sections:
                    print(f"  第 {section['rank']} 条 {section['chunk_id']}  {section['title']}")
                    print("  原文开头  " + section["text"].split("\n\n", 1)[0])
                    print("  出处  " + section["source_url"])
                inputs = requests.get(event["call"], {})
                if data["target_version"] == version and any(
                    inputs.get(key) == value for key, value in observed_failures.items()
                ):
                    lookups_after_failure[event["tool_id"]] = digest
        elif kind == "worker_stop":
            print(f"模型会话结束  {event['reason']} {event.get('error', '')}".rstrip())
            finished = event["reason"] == "model_final"
        elif kind == "supervisor_stop":
            print(f"工作副本结束  {event['reason']}，Git 状态  {event['git_status'] or '干净'}")
            clean_exit = (
                event["reason"] == "exited"
                and event["worker_exit"] == 0
                and not event["git_status"]
                and not event["partial_log_bytes"]
            )
    print(f"实际报错 → 后续查询 → 原样返回到后续模型请求并收到回复  {'已核对' if received else '未观察到完整链路'}")
    return received and finished and clean_exit


def run() -> bool:
    registry = json.loads(REGISTRY.read_text(encoding="utf-8"))
    CACHE.mkdir(exist_ok=True)
    directory = Path(tempfile.mkdtemp(prefix="phase4-doc-lookup-", dir=CACHE))
    trace = directory / "trace.jsonl"
    print(f"本次运行的原始轨迹  {trace}", flush=True)
    with tempfile.TemporaryDirectory(prefix="corecoder-doc-lookup-") as scratch:
        checkout = Path(scratch) / "checkout"
        prepare_checkout(CASES / PUBLIC_CASE, registry["cases"][PUBLIC_CASE], checkout)
        started = time.monotonic()
        stop, code = supervise(
            [sys.executable, "-B", str(Path(__file__).resolve()), "--worker", str(trace), str(started)],
            checkout,
            started + registry["comparison"]["model_groups"]["wall_seconds_per_task"],
        )
        changes = git(checkout, "status", "--porcelain").decode()
    events, partial = read_events(trace)
    end = {
        "event": "supervisor_stop",
        "seconds": round(time.monotonic() - started, 3),
        "reason": stop or "exited",
        "worker_exit": code,
        "git_status": changes,
        "partial_log_bytes": partial,
    }
    with trace.open("a", encoding="utf-8") as file:
        file.write(json.dumps(end, ensure_ascii=False) + "\n")
    return review([*events, end])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--replay", "--review", type=Path, help="Show and check a saved trace offline with Chinese explanations")
    modes.add_argument("--worker", nargs=2, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.worker:
        sys.exit(worker(Path(args.worker[0]), float(args.worker[1])))
    if args.replay:
        try:
            with args.replay.open(encoding="utf-8") as file:
                passed = review([json.loads(line) for line in file])
        except (KeyError, TypeError, ValueError) as exc:
            print(f"Invalid trace: {exc}", file=sys.stderr)
            sys.exit(1)
        sys.exit(0 if passed else 1)
    sys.exit(0 if run() else 1)
