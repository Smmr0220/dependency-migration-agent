"""Replay and verify a recorded documentation lookup without sending model requests."""

import argparse
import json
import sys
from hashlib import sha256
from pathlib import Path

from corecoder.tools.search_migration_docs import SearchMigrationDocs

CHECK_TOOL = "run_public_checks"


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
        elif kind == "tool_result" and event["name"] in {CHECK_TOOL, SearchMigrationDocs.name}:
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
            if event["name"] == CHECK_TOOL:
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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--replay", "--review", type=Path, required=True, help="Path to the recorded JSONL trace")
    args = parser.parse_args()
    try:
        with args.replay.open(encoding="utf-8") as file:
            passed = review([json.loads(line) for line in file])
    except (KeyError, TypeError, ValueError) as exc:
        print(f"Invalid trace: {exc}", file=sys.stderr)
        return 1
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
