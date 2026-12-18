"""5.2 offline acceptance: replay public output through migrate-repo and inspect two actual requests."""

import argparse
import json
import tempfile
from hashlib import sha256
from pathlib import Path

from replay import FIXTURES, ROOT, load_runs, sample_contents

from corecoder.llm import LLMResponse, ToolCall
from corecoder.migration.repository import RepositoryTask
from corecoder.migration.runner import run_migration


class ScriptedReader:
    model, extra = "scripted-log-reader", {}
    total_prompt_tokens = total_completion_tokens = 0

    def __init__(self):
        self.requests = []

    def chat(self, messages, tools):
        state = json.loads(messages[-1]["content"])
        self.requests.append(state)
        if len(self.requests) == 1:
            if "read_check_log" not in [s["function"]["name"] for s in tools]:
                raise ValueError("调查阶段没有提供日志工具")
            return LLMResponse(tool_calls=[ToolCall("read-log", "read_check_log", {
                "reason": "核对第一个异常前的导入语句", "check_id": state["check_log"]["check_id"],
                "start_line": 18, "end_line": 21,
            })])
        return LLMResponse()


def verify(output):
    fixed = json.loads((FIXTURES / "baseline.json").read_text())
    runs = load_runs(fixed)
    long_log = sample_contents(fixed, runs)["long.log"].encode()
    spec = fixed["samples"]
    baseline = next(event["report"] for event in runs[spec["run"]].values() if event["event"] == "baseline")
    cache = ROOT / ".tmp/geojson-pydantic"
    client = ScriptedReader()
    with tempfile.TemporaryDirectory(prefix="corecoder-5-2-input-") as work:
        old, target = Path(work) / "v1.log", Path(work) / "v2.log"
        old.write_bytes(baseline["output"].encode())
        target.write_bytes(long_log)
        # Both exits and byte streams are controlled inputs to the real public-check subprocess.
        replay_command = (
            "import pathlib, pydantic, sys\n"
            "old = pydantic.__version__.startswith('1.')\n"
            "sys.stdout.buffer.write(pathlib.Path(sys.argv[1 if old else 2]).read_bytes())\n"
            "sys.exit(0 if old else 1)"
        )
        task = RepositoryTask(
            repository=cache / "source", commit=fixed["task"]["base"], editable=Path(fixed["task"]["editable"]),
            goal="核对公开测试日志中第一次导入异常的原文", old_python=cache / "v1/bin/python",
            target_python=cache / "v2/bin/python", target_version="2.0.2",
            command=("python", "-c", replay_command, str(old), str(target)), dependencies=(), timeout=30,
        )
        report = run_migration(task, output, 2, client)

    if len(client.requests) != 2:
        raise ValueError(f"未得到两轮请求，见 {output / 'summary.json'}")
    first, second = client.requests
    ref = first["check_log"]
    stored = output / "check-logs" / (ref["check_id"] + ".log")
    check = report["target"]
    old_policy = spec["baseline_long_log"]
    tail = check["output"].encode()
    recovered, = [item for item in second["observations"] if item["tool"] == "read_check_log"]
    header, _, text = recovered["result"].partition("\n")
    expected = b"".join(long_log.splitlines(keepends=True)[17:21])
    events = [json.loads(line) for line in (output / "trace.jsonl").read_text().splitlines()]
    recorded = [json.loads(e["messages"][-1]["content"]) for e in events if e["event"] == "model_request"]
    if (recorded != client.requests or stored.read_bytes() != long_log or check["check_log"] != ref
            or ref["omitted_bytes"] != 0 or ref["exception_line"] != 21 or ref["diagnostic_lines"] != [8, 21]
            or spec["error_prefix"] not in first["checks"] or spec["error_prefix"].encode() in tail
            or b"from pydantic.generics import GenericModel" in first["checks"].encode()
            or check["omitted_output_bytes"] != old_policy["omitted_output_bytes"]
            or sha256(tail).hexdigest() != old_policy["captured_tail_sha256"] or text.encode() != expected):
        raise ValueError("归档、旧报告或模型下一轮实际收到的原文与 5.1 样本不一致")

    print(f"5.1 固定长日志　{len(long_log):,} 字节；旧报告省略 {check['omitted_output_bytes']:,} 字节")
    print(f"第一轮诊断　{ref['check_id']}　日志第 {ref['exception_line']} 行　{first['checks'].strip()}")
    print(f"可读行　{ref['readable_lines']}　回溯行　{ref['diagnostic_lines']}　归档省略 {ref['omitted_bytes']} 字节")
    print(f"脚本指定读取，下一轮请求中的工具结果如下\n{header}\n{text}", end="")
    print(f"逐字节核对通过　4 行，{len(expected)} 字节。两轮均由脚本接收。\n本次迁移入口的原始记录　{output}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, help="保存归档和原始请求的新目录")
    args = parser.parse_args()
    output = args.output or Path(tempfile.mkdtemp(prefix="phase5-log-", dir=ROOT / ".tmp")) / "run"
    verify(output.absolute())
