"""Run one generic CoreCoder session inside the supervisor's task checkout."""

import json
import sys
import threading
import time
from hashlib import sha256
from pathlib import Path

from public_checks import PUBLIC_CASE, RunPublicChecks
from verify import REGISTRY

from corecoder.agent import Agent
from corecoder.llm import LLM
from corecoder.tools.scoped_source import CheckoutSources, SourceEditTool, SourceGrepTool, SourceReadTool

MODEL = "qwen38-flash-next"
ENDPOINT = "http://127.0.0.1:8000/v1"


class Journal:
    def __init__(self, path, started):
        self.file = path.open("x", encoding="utf-8", buffering=1)
        self.started = started
        self.lock = threading.Lock()

    def emit(self, event, **data):
        with self.lock:
            item = {"event": event, "seconds": round(time.monotonic() - self.started, 3), **data}
            self.file.write(json.dumps(item, ensure_ascii=False) + "\n")


class CallLimit(Exception):
    pass


class MeasuredLLM(LLM):
    def __init__(self, budget, journal):
        super().__init__(
            model=MODEL,
            base_url=ENDPOINT,
            api_key="local",
            temperature=budget["temperature"],
            max_tokens=budget["max_output_tokens_per_call"],
            timeout=30,
        )
        self.client = self.client.with_options(max_retries=0)
        self.limit = budget["max_model_calls_per_task"]
        self.calls = 0
        self.journal = journal

    def _call_with_retry(self, params, max_retries=1):
        # Every chat-completion submission, including a summary or stream retry, consumes one slot.
        if self.calls >= self.limit:
            raise CallLimit
        self.calls += 1
        purpose = "agent" if params.get("tools") else "context_summary"
        tool_inputs = {
            msg["tool_call_id"]: sha256(msg["content"].encode()).hexdigest()
            for msg in params["messages"]
            if msg["role"] == "tool"
        }
        self.journal.emit(
            "model_request", call=self.calls, purpose=purpose, input_messages=len(params["messages"]), tool_inputs=tool_inputs
        )
        print(f"模型请求 {self.calls}/{self.limit} ({purpose})", flush=True)
        try:
            return super()._call_with_retry(params, max_retries=1)
        except Exception as exc:
            self.journal.emit("model_error", call=self.calls, error=f"{type(exc).__name__}: {exc}")
            raise

    def _drain(self, stream, on_token, on_reasoning):
        usage = None
        finish = None

        def observed_chunks():
            nonlocal usage, finish
            for chunk in stream:
                if getattr(chunk, "usage", None) is not None:
                    usage = {"prompt_tokens": chunk.usage.prompt_tokens, "completion_tokens": chunk.usage.completion_tokens}
                if chunk.choices and chunk.choices[0].finish_reason is not None:
                    finish = chunk.choices[0].finish_reason
                yield chunk

        try:
            response = super()._drain(observed_chunks(), on_token, on_reasoning)
        except Exception as exc:
            self.journal.emit("model_error", call=self.calls, error=f"{type(exc).__name__}: {exc}")
            raise
        message = response.message
        message.pop("reasoning_content", None)
        self.journal.emit("model_response", call=self.calls, usage=usage, finish_reason=finish, message=message)
        return response


class ObservedAgent(Agent):
    def __init__(self, llm, journal, **kwargs):
        super().__init__(llm, **kwargs)
        self.journal = journal

    def _exec_tool(self, tc):
        self.journal.emit("tool_start", call=self.llm.calls, tool_id=tc.id, name=tc.name, arguments=tc.arguments)
        result = super()._exec_tool(tc)
        self.journal.emit("tool_result", call=self.llm.calls, tool_id=tc.id, name=tc.name, result=result)
        if tc.name == "run_public_checks" and result.startswith("{"):
            report = json.loads(result)
            print(f"  公开检查 {report['status']} / {report['stage']}，已执行 {report['tests_run']} 条", flush=True)
        else:
            print(f"  {tc.name} {tc.arguments.get('file_path', '')}", flush=True)
        return result


class OrderedEditsAgent(ObservedAgent):
    """Keep a batch with a write in request order so a check sees a definite checkout."""

    def _exec_tools_parallel(self, tool_calls, on_tool=None):
        dispatch = super()._exec_tools_parallel
        if any(tc.name == SourceEditTool.name for tc in tool_calls):
            return [dispatch([tc], on_tool)[0] for tc in tool_calls]
        return dispatch(tool_calls, on_tool)


def user_task(case, version):
    """Keep the registered user message identical for both model groups."""
    return (
        f"{case['task']} 目标环境为原生 Pydantic {version}。"
        f"可修改 {case['editable']}/ 内已有的 Python 源码。坐标输出须保留经纬度顺序和西经负号。"
        "请运行公开检查，根据实际结果自行定位、修改并复测，尽力完成迁移。结束时说明已验证的结果和剩余问题。"
    )


def run(trace_file, started):
    registry = json.loads(REGISTRY.read_text(encoding="utf-8"))
    case = registry["cases"][PUBLIC_CASE]
    budget = registry["comparison"]["model_groups"]
    journal = Journal(trace_file, started)
    try:
        llm = MeasuredLLM(budget, journal)
        served = next((m for m in llm.client.models.list().data if m.id == MODEL), None)
        if served is None or getattr(served, "max_model_len", None) != budget["context_tokens"]:
            raise ValueError("Local model ID or context window differs from the registered configuration")
        sources = CheckoutSources(Path.cwd(), case["editable"])
        tools = [
            RunPublicChecks(Path.cwd(), PUBLIC_CASE, registry),
            SourceGrepTool(sources),
            SourceReadTool(sources, include_version=True),
            SourceEditTool(sources),
        ]
        agent = ObservedAgent(llm, journal, tools=tools, max_rounds=llm.limit, max_context_tokens=budget["context_tokens"])
        question = user_task(case, registry["environments"]["v2"]["pydantic"])
        journal.emit(
            "session",
            model=served.id,
            context_tokens=served.max_model_len,
            question=question,
            system=agent._full_messages()[0]["content"],
            tools=agent._tool_schemas(),
        )
        answer = agent.chat(question)
        if agent.messages and agent.messages[-1]["role"] == "assistant" and not agent.messages[-1].get("tool_calls"):
            reason = "model_final" if answer.strip() else "empty_model_reply"
        else:
            reason = "call_limit"
        journal.emit("worker_stop", reason=reason, answer=answer)
    except CallLimit:
        journal.emit("worker_stop", reason="call_limit")
    except Exception as exc:  # noqa: BLE001 -- archive the cause before the supervisor verifies the partial patch.
        journal.emit("worker_stop", reason="worker_error", error=f"{type(exc).__name__}: {exc}")
        return 2
    finally:
        journal.file.close()
    return 0


if __name__ == "__main__":
    sys.exit(run(Path(sys.argv[1]), float(sys.argv[2])))
