"""Phase 5.3. Replay the same public inputs, tool choices and two request stages."""

import argparse
import io
import json
import subprocess
import tempfile
from hashlib import sha256
from pathlib import Path

from frozen_agent import DirectMigration
from replay import FIXTURES, ROOT, load_runs, sample_contents

from corecoder.llm import LLM, LLMResponse, ToolCall
from corecoder.migration.agent import EDIT, MORE
from corecoder.migration.context import InputBudgetExceeded, RequestBudget, numbered_rows
from corecoder.tools.read_check_log import CheckLogs
from corecoder.tools.scoped_source import CheckoutSources

REFERENCE = FIXTURES / "requests.json"
FAULT = "geojson_pydantic/features.py"
CATALOG = "geojson_pydantic/sample_catalog.py"
PAGE_SIZE = 32
PAGES = 24


class Receiver:
    def __init__(self, choices):
        self.extra = {"max_tokens": 3072}
        self.choices = choices
        self.requests = []

    def chat(self, messages, tools):
        self.requests.append({"messages": messages, "tools": tools})
        return LLMResponse(tool_calls=self.choices.pop(0))


def calls_for(case):
    if case == "log":
        return [ToolCall("log", "read_check_log", {
            "check_id": "check-0002", "start_line": 18, "end_line": 21, "reason": "核对异常前的导入语句",
        })]
    choices = [ToolCall("source", "read_file", {"file_path": FAULT, "reason": "核对失败导入和引用"})]
    if case == "pressure":
        for page in range(PAGES):
            choices.append(ToolCall(f"page-{page}", "read_file", {
                "file_path": CATALOG, "offset": 1 + page * PAGE_SIZE, "limit": PAGE_SIZE, "reason": "核对其他字段",
            }))
    choices.append(ToolCall("manual", "search_migration_docs", {"query": ["GenericModel", "generics"], "reason": "核对泛型迁移规则"}))
    return choices


def collect(case, work, samples, baseline_output, **agent_options):
    root = work / "source"
    (root / "geojson_pydantic").mkdir(parents=True)
    (root / FAULT).write_bytes(samples[f"before/{FAULT}"].encode())
    # Ordinary, distinct source rows in a purpose-built pressure fixture.
    (root / CATALOG).write_text("".join(
        f'field_{i:04d} = "订单字段 {i}，已核对用户提交的配送地址、收件人和签收记录。"  # {sha256(str(i).encode()).hexdigest()[:16]}\n'
        for i in range(PAGES * PAGE_SIZE)
    ), encoding="utf-8")
    subprocess.run(["git", "init", "-q", root], check=True)
    subprocess.run(["git", "-C", root, "add", "geojson_pydantic"], check=True)
    logs = CheckLogs(work / "logs")
    for env, data in (("baseline", baseline_output), ("target", samples["long.log" if case == "log" else "short.log"])):
        raw = data.encode()
        ref = logs.capture(io.BytesIO(raw), len(raw), environment=env, patch_sha256=sha256(b"").hexdigest())
    diagnostic = logs.read_lines(ref["check_id"], *ref["diagnostic_lines"]).decode()
    choices = calls_for(case)
    client = Receiver([choices, []])
    events = []
    agent = DirectMigration(client, CheckoutSources(root, "geojson_pydantic"), "2.0.2",
                            "迁移到 Pydantic V2 并保持已有业务行为", lambda event, **data: events.append((event, data)),
                            logs=logs, **agent_options)
    agent.start_fault(diagnostic, ref)
    agent.step(1)
    agent.step(2)
    inputs = [{"name": tc.name, "arguments": tc.arguments} for tc in choices]
    returned = [sha256(data["result"].encode()).hexdigest() for event, data in events if event == "tool_result"]
    if len(returned) != len(choices):
        raise ValueError("固定的工具动作未全部执行")
    return client.requests, {"actions": inputs, "tool_result_sha256": returned}, events, agent


def fixed_samples():
    spec = json.loads((FIXTURES / "baseline.json").read_text())
    runs = load_runs(spec)
    old = next(e["report"]["output"] for e in runs[spec["samples"]["run"]].values() if e["event"] == "baseline")
    return sample_contents(spec, runs), old


def state_of(request):
    return json.loads(request["messages"][-1]["content"])


def require(ok, message):
    if not ok:
        raise ValueError(message)


def verify_evidence(case, state, samples):
    require(state["check_log"]["check_id"] == "check-0002" and state["fault_source"] == [FAULT, 6]
            and "cannot import name 'GenericModel'" in state["checks"] and state["editable"] == "geojson_pydantic",
            "当前编号、故障位置、异常或授权范围与样本不符")
    if case == "log":
        page, = state["observations"]
        expected = "".join(samples["long.log"].splitlines(keepends=True)[17:21]).encode()
        header, _, body = page["result"].partition("\n")
        require(page["tool"] == "read_check_log" and "check-0002" in header and "lines=18-21" in header
                and body.encode() == expected and len(expected) == 404, "下一轮没有收到指定日志行的原始字节")
        return {"log_lines": [18, 21], "log_bytes": len(expected), "log_sha256": sha256(expected).hexdigest()}
    source, = [v["result"] for v in state["observations"] if v["tool"] == "read_file" and v["arguments"]["file_path"] == FAULT]
    data = samples[f"before/{FAULT}"]
    rows = numbered_rows(source)
    needed = [6, 16, 36]
    require(source.splitlines()[0] == "version: " + sha256(data.encode()).hexdigest()
            and all(rows.get(i) == data.splitlines()[i - 1] for i in needed), "原版故障源码的关键行不完整")
    hit, = [v for v in state["observations"] if v["tool"] == "search_migration_docs"]
    document = json.loads(hit["result"])
    section = document["sections"][0]
    require(document["target_version"] == "2.0.2" and section["chunk_id"] == "pydantic/2.0.2/migration:L111"
            and "BaseModel, Generic[T]" in section["excerpt"] and section["source_url"].endswith("#L111-L126")
            and hit["arguments"]["query"] == ["GenericModel", "generics"], "缺少带版本、出处和原文的手册命中")
    return {"fault_lines": needed, "document_id": section["chunk_id"]}


def verify_edit(agent, events):
    client = agent.llm
    state = state_of(client.requests[-1])
    omitted, = [ref for ref in state["reread"] if ref.get("file_path") == CATALOG]
    number = omitted["lines"][0][0]
    path = agent.sources.root / CATALOG
    before = path.read_bytes()
    version = sha256(before).hexdigest()
    require(omitted["version"] == version and number not in agent.visible.get((CATALOG, version), set()), "测试行未被裁剪")
    replacement = 'verified_field = "accepted after reread"'
    edit = ToolCall("edit", EDIT, {"file_path": CATALOG, "changes": [{"start": number, "end": number, "replacement": replacement}],
                                  "reason": "核对可编辑行是否与刚发出的请求一致"})
    client.choices.append([edit])
    require(not agent.step(3) and path.read_bytes() == before, "模型未看到的行被修改")
    refused = next(e["reason"] for kind, e in events if kind == "action_refused" and e["tool"] == EDIT)
    require("visible" in refused and number not in agent.visible.get((CATALOG, version), set()), "拒绝原因或实际请求不符")
    client.choices.append([ToolCall("reread", MORE, {"tool": "read_file", "file_path": CATALOG,
                                                     "offset": number, "limit": 1, "reason": "需要被省略行的原文"})])
    require(not agent.step(4) and path.read_bytes() == before, "补查时不应修改文件")
    client.choices.append([edit])
    require(agent.step(5) and number in agent.visible[(CATALOG, version)], "重读并展示后仍无法修改该行")
    lines = before.decode().splitlines(keepends=True)
    lines[number - 1] = replacement + "\n"
    require(path.read_bytes() == "".join(lines).encode(), "实际变动超出指定行")
    return {"file": CATALOG, "line": number, "omitted_ranges": omitted["lines"], "refusal": refused,
            "before_sha256": version, "after_refusal_sha256": version, "after_edit_sha256": sha256(path.read_bytes()).hexdigest(),
            "reread_turn": 4, "visible_and_edited_turn": 5}


def verify_stop(agent, events):
    before = len(agent.llm.requests)
    agent.budget = RequestBudget(4608, 3072)
    agent.start_fault(agent.output, agent.check_log)
    try:
        agent.step(6)
    except InputBudgetExceeded as exc:
        kind, entry = events[-1]
        require(kind == "input_budget_exceeded" and entry["check_id"] == "check-0002" and entry["input_budget"] == exc.audit
                and len(agent.llm.requests) == before, "超预算停止没有留下证据，或发出了生成请求")
        return {"reason": kind, "check_id": entry["check_id"], "input_budget": exc.audit, "generation_calls": 0}
    raise ValueError("最小输入超过预算时没有停止")


def verify(output, live):
    output.mkdir(parents=True, exist_ok=False)
    baseline = json.loads(REFERENCE.read_text())
    samples, old = fixed_samples()
    llm = LLM(model="qwen38-flash-next", api_key="local", base_url="http://127.0.0.1:8000/v1",
              temperature=0, max_tokens=3072, timeout=120) if live else None
    budget = RequestBudget.for_llm(llm, 128000) if live else RequestBudget()
    result = {"reference_sha256": sha256(REFERENCE.read_bytes()).hexdigest(), "mode": "local-vllm" if live else "offline-estimate",
              "cases": {}, "calibration": {}}

    def measured(request):
        audit = budget.measure(**request)
        if live:
            require(audit["method"] == "vllm/tokenize" and audit["server_window"] == 16384, "本地计数接口或 16k 窗口未确认")
        return audit

    with tempfile.TemporaryDirectory() as temp, (output / "requests.jsonl").open("x", encoding="utf-8") as trace:
        for name in ("normal", "log", "pressure"):
            frozen = baseline["cases"][name]
            req, inputs, events, agent = collect(name, Path(temp) / name, samples, old, budget=budget)
            require(all(inputs[k] == frozen[k] for k in inputs) and [r["tools"] for r in req] == [r["tools"] for r in frozen["requests"]],
                    "5.2 与 5.3 的输入、工具动作、返回值或完整工具定义不一致")
            first, second = req
            require(not state_of(first)["observations"], "首轮混入尚未取得的工具结果")
            audit = next(e["input_budget"] for kind, e in events if kind == "model_request" and e["call"] == 2)
            require(measured(second)["input_tokens"] == audit["input_tokens"] <= audit["input_limit"], "实际发出的请求超出预算")
            item = {"actions_and_results": len(inputs["actions"]), "before_5_2": measured(frozen["requests"][-1]),
                    "after_5_3": audit, **verify_evidence(name, state_of(second), samples)}
            result["cases"][name] = item
            if name == "normal":
                calibration_requests = (first, second)
            if name == "pressure":
                uncut, all_inputs, _, _ = collect(name, Path(temp) / "uncut", samples, old, budget=RequestBudget(1_000_000))
                require(all_inputs == inputs and len(state_of(uncut[-1])["observations"]) == len(inputs["actions"]),
                        "未裁剪候选没有保留同一批完整结果")
                item["unpruned_candidate"] = measured(uncut[-1])
                require(item["unpruned_candidate"]["input_tokens"] > audit["input_limit"] and audit["optional_kept"] < PAGES,
                        "压力样本没有真正超过预算")
                result["edit"] = verify_edit(agent, events)
                result["minimum_request"] = verify_stop(agent, events)
            for kind, event in events:
                trace.write(json.dumps({"case": name, "event": kind, **event}, ensure_ascii=False) + "\n")
            print(f"{name}: 5.2 {item['before_5_2']['input_tokens']} → 5.3 {audit['input_tokens']} / {audit['input_limit']}"
                  f" ({audit['method']})", flush=True)
            if name == "normal":
                print(f"  故障源码第 6、16、36 行均与原版一致，文档 {item['document_id']}", flush=True)
            if name == "log":
                print(f"  检查 check-0002 的第 18–21 行，{item['log_bytes']} 字节逐字节相同", flush=True)
            if name == "pressure":
                print(f"  全放进去需要 {item['unpruned_candidate']['input_tokens']}，实际保留 {audit['optional_kept']}/{PAGES} 段普通读取", flush=True)
                print(f"  第 {result['edit']['line']} 行首次被拒，原文件字节相同；第 4 轮补读，第 5 轮仅该行被修改", flush=True)

    def save():
        (output / "results.json").write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    save()
    if live:
        with (output / "calibration.jsonl").open("x", encoding="utf-8", buffering=1) as raw:
            for request in calibration_requests:
                stage = state_of(request)["stage"]
                pre = measured(request)
                raw.write(json.dumps({"stage": stage, "model": llm.model, "settings": llm.extra, "request": request,
                                      "preflight": pre}, ensure_ascii=False) + "\n")
                response = llm.chat(**request)
                usage = response.prompt_tokens
                message = response.message
                message.pop("reasoning_content", None)
                record = {"model": llm.model, "preflight": pre["input_tokens"], "prompt_tokens": usage,
                          "difference": usage - pre["input_tokens"], "completion_tokens": response.completion_tokens}
                raw.write(json.dumps({"stage": stage, "reply": message, **record}, ensure_ascii=False) + "\n")
                result["calibration"][stage] = record
                save()
                require(usage > 0 and usage <= pre["input_limit"], "本地服务没有返回有效、预算内的实际输入用量")
                print(f"{stage}: 发送前 {pre['input_tokens']}，服务返回 prompt_tokens={usage}，差额 {usage - pre['input_tokens']}", flush=True)
    print(f"隐藏行先被拒绝，重读后写入；最小输入超限时生成调用 0 次。原始轨迹和报告　{output}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", help="本地 vLLM 精确分词，并在调查、决策各生成一次核对用量")
    parser.add_argument("--output", type=Path, help="保存原始轨迹和报告的新目录")
    args = parser.parse_args()
    if args.output is None:
        (ROOT / ".tmp").mkdir(exist_ok=True)
        args.output = Path(tempfile.mkdtemp(prefix="phase5-request-", dir=ROOT / ".tmp")) / "run"
    verify(args.output.absolute(), args.live)
