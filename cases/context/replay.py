"""Offline lesson 5.1: compare an earlier tool result with the messages actually sent to Qwen."""

import argparse
import json
import sys
from hashlib import sha256
from pathlib import Path

from phase5_api import numbered_rows, source_ranges

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
RUNS = HERE.parent / "geojson-pydantic/direct-migration"


def check_digest(data, expected, label):
    if sha256(data).hexdigest() != expected:
        raise ValueError(f"{label} 的 SHA-256 与登记值不一致")


def load_runs(baseline):
    runs = {}
    for name, digest in baseline["trace_sha256"].items():
        data = (RUNS / name / "trace.jsonl").read_bytes()
        check_digest(data, digest, name)
        records = {i: json.loads(line) for i, line in enumerate(data.splitlines(), 1)}
        if any(records[1][key] != value for key, value in baseline["task"].items()):
            raise ValueError(f"{name} 的模型配置、任务版本或授权范围与登记值不一致")
        runs[name] = records
    return runs


def describe_call(call):
    function = call["function"]
    args = json.loads(function["arguments"])
    if function["name"] == "apply_source_edits":
        lines = "、".join(str(change["start"]) for change in args["changes"])
        return f"apply_source_edits 修改 {args['file_path']} 的第 {lines} 行"
    path = args["file_path"]
    return f"{function['name']} {path}（从第 {args.get('offset', 1)} 行）"


def show_turn(turn, records, source):
    read, request, reply = (records[turn[key]] for key in ("read", "request", "reply"))
    path = source["path"]
    if (read["event"], read["tool"], read["args"]["file_path"]) != ("tool_result", "read_file", path):
        raise ValueError("登记的工具记录与故障文件不一致")
    if (request["event"], reply["event"], request["call"], reply["call"]) != (
        "model_request", "model_response", turn["call"], turn["call"],
    ):
        raise ValueError("请求与回复的轮次不匹配")
    prior = numbered_rows(read["result"])
    labels = {int(n): line for n, line in source["lines"].items()}
    if any(prior.get(n) != text for n, text in labels.items()):
        raise ValueError("原始工具结果与预标注的源码不一致")

    state = json.loads(request["messages"][-1]["content"])
    version = read["result"].splitlines()[0]
    visible = {}
    for view in state["observations"]:
        if view["tool"] == "read_file" and view["arguments"]["file_path"] == path and view["result"].startswith(version + "\n"):
            visible.update(numbered_rows(view["result"]))
    found = [n for n, text in labels.items() if visible.get(n) == text]
    in_traceback = labels[6] in {line.strip() for line in state["checks"].splitlines()}
    if found != turn["visible"] or not in_traceback or state["fault_source"] != [path, 6]:
        raise ValueError("请求中的源码窗口、回溯或故障位置与预标注不一致")
    # A line may still occur in the traceback after its numbered source window has been evicted.
    whole_message = "\n".join(message["content"] for message in request["messages"])
    if any((labels[n] in whole_message) != (n in found) for n in (16, 36)):
        raise ValueError("类定义在请求其他字段中的可见性与登记结果不一致")

    print(f"\n{turn['run']} 第 {turn['call']} 轮　轨迹第 {turn['read']} → {turn['request']} → {turn['reply']} 条")
    print(f"  工具先前读回    {path} 第 {min(prior)}–{max(prior)} 行")
    print("  发给 Qwen 的回溯仍有第 6 行导入语句")
    if found:
        print("  发给 Qwen 的源码摘录含关键行　", "、".join(map(str, found)))
    else:
        print("  本次请求缺少这个文件的源码摘录，第 16、36 行的类定义也已消失")
    for call in reply["message"]["tool_calls"]:
        print("  Qwen 随后请求   ", describe_call(call))


def sample_contents(baseline, runs):
    spec = baseline["samples"]
    records = runs[spec["run"]]
    short = records[spec["check_record"]]["report"]["output"]
    long_log = short + spec["padding_line"] * spec["padding_count"]
    error_lines = [i for i, text in enumerate(short.splitlines(), 1) if text.startswith(spec["error_prefix"])]
    if error_lines != spec["error_lines"]:
        raise ValueError("公开报错原文的行号已变化")
    short_case = spec["baseline_short_log"]
    short_request = records[short_case["request_record"]]["messages"][-1]["content"]
    check_digest(json.loads(short_request)["checks"].encode(), short_case["request_checks_sha256"], "原短日志请求")
    # Replay the registered 4.7 limits. The synthetic suffix contains no checkout paths to normalize.
    policy = baseline["policy"]
    captured = long_log.encode()[-policy["command_tail_bytes"]:]
    sent = captured.decode()[-policy["diagnostic_tail_chars"]:]
    expected = spec["baseline_long_log"]
    check_digest(captured, expected["captured_tail_sha256"], "长日志的 4.7 采集结果")
    check_digest(sent.encode(), expected["request_checks_sha256"], "长日志的 4.7 请求节选")
    if len(long_log.encode()) - len(captured) != expected["omitted_output_bytes"]:
        raise ValueError("长日志的截断字节数与登记值不一致")
    if (spec["error_prefix"] in sent) != expected["error_visible"]:
        raise ValueError("长日志中错误原文的可见性与登记值不一致")

    path = baseline["source"]["path"]
    read = records[spec["read_record"]]["result"]
    rows = numbered_rows(read)
    # This archived source is a complete LF-terminated file. Verify its exact bytes before replaying the edit.
    before = "".join(rows[n] + "\n" for n in range(1, len(rows) + 1))
    check_digest(before.encode(), read.splitlines()[0].removeprefix("version: "), path)
    call, = records[spec["edit_reply_record"]]["message"]["tool_calls"]
    args = json.loads(call["function"]["arguments"])
    result = records[spec["edit_result_record"]]
    if (call["function"]["name"], args["file_path"], result["tool_id"], result["result"].splitlines()[0]) != (
        "apply_source_edits", path, call["id"], f"Edited {path}",
    ):
        raise ValueError("源码版本样本缺少该次写入成功的记录")
    after = source_ranges(before, args["changes"], rows)
    for text, (number, expected) in ((before, spec["old_line"]), (after, spec["new_line"])):
        if text.splitlines()[number - 1] != expected:
            raise ValueError("源码样本的定位行不一致")

    samples = {"short.log": short, "long.log": long_log, f"before/{path}": before, f"after/{path}": after}
    for key, text in samples.items():
        check_digest(text.encode(), spec["sha256"][key], key)
    return samples


def main():
    baseline = json.loads((HERE / "baseline.json").read_text(encoding="utf-8"))
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sample", choices=baseline["samples"]["sha256"], help="按原字节输出指定的固定样本")
    args = parser.parse_args()
    runs = load_runs(baseline)
    samples = sample_contents(baseline, runs)
    if args.sample:
        sys.stdout.buffer.write(samples[args.sample].encode())
        return

    print("5.1 离线回放　原始工具从 GeoJSON 外部项目的要素模型读回了以下三行")
    path = baseline["source"]["path"]
    original = samples[f"before/{path}"].splitlines()
    for n in baseline["source"]["lines"]:
        print(f"  {n}\t{original[int(n) - 1]}")
    for turn in baseline["turns"]:
        show_turn(turn, runs[turn["run"]], baseline["source"])

    changed = [p for p, digest in baseline["working_source_sha256"].items()
               if not (ROOT / p).is_file() or sha256((ROOT / p).read_bytes()).hexdigest() != digest]
    print("\n固定样本已核对　真实短日志、扩展长日志、同一文件编辑前后两个版本")
    if changed:
        print("当前工作区与登记时不同，以上仍按原始轨迹回放　", "、".join(changed))
    else:
        print("当前工作区的四个关键实现文件与登记的 4.7 指纹一致")


if __name__ == "__main__":
    main()
