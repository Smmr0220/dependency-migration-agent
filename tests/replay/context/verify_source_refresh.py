"""5.4. Compare the received request and the working file across the same revision change."""

import argparse
import difflib
import io
import json
import re
import subprocess
import tempfile
from hashlib import sha256
from pathlib import Path

from frozen_agent import DirectMigration
from replay import FIXTURES, ROOT, load_runs
from verify_request_budget import FAULT, fixed_samples, require, state_of

from corecoder.llm import LLMResponse, ToolCall
from corecoder.migration.agent import EDIT, MORE
from corecoder.migration.context import numbered_rows
from corecoder.migration.repository import RepositoryTask
from corecoder.migration.runner import run_migration
from corecoder.tools.read_check_log import CheckLogs
from corecoder.tools.scoped_source import CheckoutSources

CONTROL = "geojson_pydantic/control.py"
COMMENT = "  # phase 5.4"
BASELINE = FIXTURES / "source-refresh.json"


class ScriptedClient:
    model = "scripted-source-refresh"
    total_prompt_tokens = total_completion_tokens = 0

    def __init__(self, replies):
        self.extra = {"max_tokens": 3072}
        self.replies = iter(replies)
        self.requests = []
        self.on_receive = None

    def chat(self, messages, tools):
        request = {"messages": messages, "tools": tools}
        self.requests.append(request)
        if self.on_receive:
            self.on_receive()
            self.on_receive = None
        reply = next(self.replies)
        return LLMResponse(tool_calls=reply(request) if callable(reply) else reply)


def read(path, offset, limit):
    return ToolCall(f"read-{Path(path).stem}-{offset}", "read_file",
                    {"file_path": path, "offset": offset, "limit": limit, "reason": "查看带版本的源码原文"})


def annotate(number, original):
    return ToolCall("annotate", EDIT, {"file_path": FAULT, "reason": "在类定义末尾添加测试注释",
                                      "changes": [{"start": number, "end": number, "replacement": original + COMMENT}]})


def received_rows(request, path):
    snapshots = {}
    for item in state_of(request)["observations"]:
        body = item["result"]
        if item["tool"] == "read_file" and item["arguments"]["file_path"] == path and body.startswith("version: "):
            version = body.split("\n", 1)[0].removeprefix("version: ")
            snapshots.setdefault(version, {}).update(numbered_rows(body))
    return snapshots


def scene(work, samples, old_log, replies):
    root = work / "source"
    (root / "geojson_pydantic").mkdir(parents=True)
    path = root / FAULT
    path.write_bytes(samples[f"before/{FAULT}"].encode())
    (root / CONTROL).write_text('COORDINATE_ORDER = ("longitude", "latitude")\n', encoding="utf-8")
    subprocess.run(["git", "init", "-q", root], check=True)
    subprocess.run(["git", "-C", root, "add", "geojson_pydantic"], check=True)
    logs = CheckLogs(work / "logs")
    for env, text in (("baseline", old_log), ("target", samples["short.log"])):
        raw = text.encode()
        ref = logs.capture(io.BytesIO(raw), len(raw), environment=env, patch_sha256=sha256(b"").hexdigest())
    events = []
    initial = [read(FAULT, 1, 18), read(CONTROL, 1, 1),
               ToolCall("docs", "search_migration_docs", {"query": ["GenericModel", "generics"], "reason": "核对目标版本手册"})]
    additional = ToolCall("more", MORE, {"tool": "read_file", "file_path": FAULT, "offset": 15, "limit": 24,
                                         "reason": "再读一段含有类定义的源码"})
    client = ScriptedClient([initial, [additional], *replies])
    agent = DirectMigration(client, CheckoutSources(root, "geojson_pydantic"), "2.0.2", "核对 GeoJSON 的泛型类定义",
                            lambda event, **data: events.append({"event": event, **data}), logs=logs)
    agent.start_fault(logs.read_lines(ref["check_id"], *ref["diagnostic_lines"]).decode(), ref)
    agent.step(1)
    agent.step(2)
    return agent, path, events


def transition(work, samples, old_log, *, during_reply=False, recovery=()):
    old = samples[f"before/{FAULT}"].splitlines()
    new = samples[f"after/{FAULT}"].encode()
    agent, path, events = scene(work, samples, old_log, [[annotate(16, old[15])], *recovery])
    if during_reply:
        agent.llm.on_receive = lambda: path.write_bytes(new)
    else:
        path.write_bytes(new)
    applied = agent.step(3)
    request = agent.llm.requests[-1]
    refusals = [e["reason"] for e in events if e["event"] == "action_refused"]
    require(not applied and bool(refusals) and path.read_bytes() == new, "旧写入没有被拒绝，或文件内容被改动")
    result = {
        "stage": state_of(request)["stage"], "tools": [s["function"]["name"] for s in request["tools"]],
        "old_version": sha256(samples[f"before/{FAULT}"].encode()).hexdigest(), "disk_version": sha256(new).hexdigest(),
        "disk_line_15": new.decode().splitlines()[14], "disk_line_16": new.decode().splitlines()[15],
        "after_refusal_sha256": sha256(path.read_bytes()).hexdigest(), "refusal": refusals[-1],
    }
    result["old_line_16_in_request"] = received_rows(request, FAULT).get(result["old_version"], {}).get(16)
    result["initial_requests_sha256"] = sha256(json.dumps(agent.llm.requests[:2], ensure_ascii=False).encode()).hexdigest()
    return agent, path, events, result


def read_search_hit(request):
    search, = [v["result"] for v in state_of(request)["observations"] if v["tool"] == "grep"]
    line, = re.findall(re.escape(FAULT) + r":(\d+): class Feature\(", search)
    return [read(FAULT, int(line), 1)]


def edit_displayed_class(request):
    rows, = received_rows(request, FAULT).values()
    (number, text), = [(n, line) for n, line in rows.items() if line.startswith("class Feature(")]
    return [annotate(number, text)]


def with_phase5_lookup_rule(request):
    """Map only the known lookup-policy change when comparing to the exact phase 5.3 request."""
    state = state_of(request)
    new_rule = "可单独补查一项，或同时请求一次读源码和一次查版本手册。编辑须单独提交。"
    if state["stage"] != "decide" or new_rule not in state["instruction"]:
        return request
    state["instruction"] = state["instruction"].replace(new_rule, "选一个工具补查。", 1)
    messages = request["messages"]
    return dict(request, messages=[*messages[:-1], dict(messages[-1], content=json.dumps(state, ensure_ascii=False))])


def verify_transition(work, samples, old_log, baseline, *, during_reply):
    recovery = ([ToolCall("locate", "grep", {"pattern": r"^class Feature\(", "reason": "重新定位当前类定义"})],
                read_search_hit, edit_displayed_class)
    agent, path, events, result = transition(work, samples, old_log, during_reply=during_reply, recovery=recovery)
    client = agent.llm
    reference = baseline["observed"]
    comparable = [with_phase5_lookup_rule(r) for r in client.requests[:2]]
    compare_hash = sha256(json.dumps(comparable, ensure_ascii=False).encode()).hexdigest()
    require(compare_hash == reference["initial_requests_sha256"] and
            all(result[k] == reference[k] for k in ("old_version", "disk_version")), "5.3 与本次的报错、源码或工具输入不同")
    result["decision_instruction_changed"] = result["initial_requests_sha256"] != compare_hash
    if during_reply:
        require(with_phase5_lookup_rule(client.requests[2]) == baseline["received_request"]
                and "changed since read_file" in result["refusal"],
                "回复前改版时没有触发原有的写前保护")
    else:
        require(result["old_line_16_in_request"] is None and EDIT not in result["tools"], "改版后仍提供旧行或编辑工具")
    for turn in (4, 5):
        require(not agent.step(turn), "搜索或重读时发生写入")
    require(agent.step(6), "新版原文返回给模型后仍不能合法写入")

    notice_turn = 4 if during_reply else 3
    notice = client.requests[notice_turn - 1]
    state = state_of(notice)
    control = received_rows(notice, CONTROL)
    require(state["stage"] == "investigate" and EDIT not in [s["function"]["name"] for s in notice["tools"]]
            and state["source_refresh"].get(FAULT) and not received_rows(notice, FAULT)
            and not any(r.get("file_path") == FAULT for r in state.get("reread", [])), "旧片段、旧行号或本轮工具不正确")
    require(state["last_check_source"] == [FAULT, 6] and state["fault_source"] is None
            and state["check_log"]["check_id"] == "check-0002" and len(control) == 1
            and "COORDINATE_ORDER" in next(iter(control.values()))[1]
            and any(v["tool"] == "search_migration_docs" and json.loads(v["result"])["sections"]
                    for v in state["observations"]), "历史检查、已查文档或未改变的对照文件不正确")
    final = state_of(client.requests[5])
    require("source_refresh" not in final and final["stage"] == "decide" and
            received_rows(client.requests[5], FAULT) == {result["disk_version"]: {15: result["disk_line_15"]}},
            "编辑时可见的版本或源码行不正确")
    before = samples[f"after/{FAULT}"]
    expected = before.splitlines(keepends=True)
    expected[14] = result["disk_line_15"] + COMMENT + "\n"
    written = path.read_bytes()
    require(written == "".join(expected).encode(), "新版文件的实际变动超出了第 15 行")
    actual_lines = written.decode().splitlines(keepends=True)
    old_lines = before.splitlines(keepends=True)
    modified = [n for n, (left, right) in enumerate(zip(old_lines, actual_lines, strict=True), 1) if left != right]
    sent = [e for e in events if e["event"] == "model_request"]
    require([{"messages": e["messages"], "tools": e["tool_schemas"]} for e in sent] == client.requests
            and all(e["input_budget"]["input_tokens"] <= e["input_budget"]["input_limit"] for e in sent),
            "轨迹中的请求、工具或预算与实际接收端不符")
    result.update(notice_turn=notice_turn, notice=state["source_refresh"][FAULT], control_visible=True,
                  reread_line=next(iter(received_rows(client.requests[5], FAULT)[result["disk_version"]])),
                  modified_lines=modified, edited_sha256=sha256(written).hexdigest(),
                  diff="".join(difflib.unified_diff(old_lines, actual_lines, fromfile=FAULT, tofile=FAULT, n=0)))
    return result, events


def verify_recheck(output):
    fixed = json.loads((FIXTURES / "baseline.json").read_text())
    sample = fixed["samples"]
    recorded = load_runs(fixed)[sample["run"]][sample["edit_reply_record"]]
    original, = recorded["message"]["tool_calls"]
    choice = original["function"]
    cache = ROOT / ".tmp/geojson-pydantic"
    task = RepositoryTask(
        repository=cache / "source", commit=fixed["task"]["base"], editable=Path(fixed["task"]["editable"]),
        goal="迁移 GeoJSON 点模型并保持坐标行为", old_python=cache / "v1/bin/python", target_python=cache / "v2/bin/python",
        target_version="2.0.2", command=("python", "-m", "unittest", "discover", "-s", str(ROOT / "cases/geojson-pydantic"),
                                        "-p", "check_*.py", "-v"), dependencies=(), timeout=30,
    )

    def read_old_error(request):
        prior = state_of(request)["prior_edits"][-1]["from_check"]["check_id"]
        old = state_of(client.requests[0])["check_log"]
        return [ToolCall("old-error", CheckLogs.name, {"reason": "核对修改前的原始异常", "check_id": prior,
                                                      "start_line": old["exception_line"], "end_line": old["exception_line"]})]

    client = ScriptedClient([
        [read(FAULT, 1, 55), ToolCall("manual", "search_migration_docs", {"query": ["GenericModel", "generics"],
                                                                        "reason": "核对目标版本的泛型迁移规则"})],
        [ToolCall(original["id"], choice["name"], json.loads(choice["arguments"]))], read_old_error, [],
    ])
    report = run_migration(task, output, 4, client)
    require(report["stop_reason"] == "call_limit" and report["accepted_edits"] == 1 and len(client.requests) == 4,
            f"登记的首次编辑和复测未完成，见 {output / 'summary.json'}")
    before, _, after, last = map(state_of, client.requests)
    old, new = before["check_log"], after["check_log"]
    patch = (output / "candidate.patch").read_bytes()
    digest = sha256(patch).hexdigest()
    old_id, new_id = old["check_id"], new["check_id"]
    link = after["prior_edits"][-1]
    require(report["baseline"]["status"] == "passed" and report["target"]["status"] == "failed" and patch
            and old_id == "check-0002" and new_id == "check-0003" and old["patch_sha256"] == sha256(b"").hexdigest()
            and new["patch_sha256"] == report["patch_sha256"] == digest
            and "GenericModel" in before["checks"] and "ErrorWrapper" in after["checks"]
            and link["from_check"] == {"check_id": old_id, "patch_sha256": old["patch_sha256"]}
            and link["recheck"] == {"status": "failed", "check_id": new_id, "patch_sha256": digest}
            and after["observations"] == [] and after["stage"] == "investigate", "新检查、补丁或源码依据的归属不正确")
    old_bytes = (output / "check-logs" / f"{old_id}.log").read_bytes()
    new_bytes = (output / "check-logs" / f"{new_id}.log").read_bytes()
    raw_line = old_bytes.splitlines(keepends=True)[old["exception_line"] - 1]
    view, = [item["result"] for item in last["observations"] if item["tool"] == CheckLogs.name]
    header, _, body = view.partition("\n")
    require(last["check_log"] == new and old_id in header and old["patch_sha256"] in header and body.encode() == raw_line
            and b"GenericModel" in raw_line and b"ErrorWrapper" in new_bytes
            and sha256(old_bytes).hexdigest() == old["stored_sha256"] and sha256(new_bytes).hexdigest() == new["stored_sha256"],
            "按旧编号取回的异常与原始日志不一致")
    sent = [json.loads(line) for line in (output / "trace.jsonl").read_text().splitlines()]
    require([{"messages": e["messages"], "tools": e["tool_schemas"]} for e in sent if e["event"] == "model_request"]
            == client.requests, "正式入口的轨迹与实际接收端不符")
    print(f"真实复测　{old_id} 的 GenericModel → {new_id} 的 ErrorWrapper；按旧编号取回的异常与归档逐字节一致。")
    return {"accepted_edits": report["accepted_edits"], "patch_bytes": len(patch), "old_check": old_id, "new_check": new_id,
            "edit_and_recheck": link, "old_environment": report["baseline"]["environment"],
            "target_environment": report["target"]["environment"], "old_error": body.rstrip(), "new_error": after["checks"].strip(),
            "old_log_line": old["exception_line"], "old_line_bytes_verified": len(raw_line), "stop_reason": report["stop_reason"]}


def verify(output, with_checks=False):
    samples, old_log = fixed_samples()
    baseline = json.loads(BASELINE.read_text())
    frozen = baseline["observed"]
    original = samples[f"before/{FAULT}"].splitlines()[15]
    require(received_rows(baseline["received_request"], FAULT)[frozen["old_version"]][16] == original
            and frozen["old_line_16_in_request"] == original and frozen["disk_line_16"] != original
            and frozen["disk_version"] == frozen["after_refusal_sha256"] and "changed since" in frozen["refusal"],
            "5.3 的冻结请求、旧行或磁盘版本与原样本不符")
    output.mkdir(parents=True, exist_ok=False)
    results = {"method": "scripted tool choices, real local source tools", "before_5_3": baseline["observed"]}
    print("5.3 对照　磁盘第 16 行已是说明文字，请求仍含旧类定义，写前检查拒绝编辑。")
    with tempfile.TemporaryDirectory() as tmp, (output / "trace.jsonl").open("x", encoding="utf-8") as trace:
        for name, late in (("between_requests", False), ("during_reply", True)):
            result, events = verify_transition(Path(tmp) / name, samples, old_log, baseline, during_reply=late)
            results[name] = result
            for event in events:
                trace.write(json.dumps({"case": name, **event}, ensure_ascii=False) + "\n")
            print(f"5.4　{'请求发出后改版' if late else '两轮之间改版'}　第 {result['notice_turn']} 轮提示重读；"
                  "旧编辑被拒，文件字节相同；重读后只修改第 15 行。")
    if with_checks:
        results["recheck"] = verify_recheck(output / "recheck")
    (output / "results.json").write_text(json.dumps(results, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"完整接收请求、工具动作和文件差异　{output}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, help="保存轨迹与差异的新目录")
    parser.add_argument("--with-checks", action="store_true", help="用已准备的 GeoJSON 仓库和两个 Python 环境实跑一次编辑与复测")
    args = parser.parse_args()
    if args.output is None:
        (ROOT / ".tmp").mkdir(exist_ok=True)
        args.output = Path(tempfile.mkdtemp(prefix="phase5-refresh-", dir=ROOT / ".tmp")) / "run"
    verify(args.output.absolute(), args.with_checks)
