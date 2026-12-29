from __future__ import annotations

import json
import re
from time import monotonic
from typing import Any

from .context import build_context, compact_result, compress, estimate
from .store import JsonStore
from .tools import ToolRegistry
from .types import AgentResult

SYSTEM_PROMPT = """You are a concise helpful assistant. Use a tool whenever it is needed. Do not invent tool results. If a tool result answers the request, explain it to the user."""


class AgentRuntime:
    def __init__(self, client: Any, store: JsonStore, tools: ToolRegistry, max_turns: int = 5, recent_messages: int = 10,
                 input_budget: int = 8192, on_text=None) -> None:
        self.client, self.store, self.tools = client, store, tools
        self.max_turns, self.recent_messages = max_turns, recent_messages
        if min(max_turns, recent_messages, input_budget) < 1:
            raise ValueError("limits must be positive")
        self.input_budget, self.on_text = input_budget, on_text

    def run(self, user_id: str, session_id: str, user_input: str) -> AgentResult:
        # 先占用 session。若已被另一个请求占用，则只入队，不并发修改上下文。
        if not self.store.claim_session(user_id, session_id, user_input):
            return AgentResult(session_id, "当前 session 正在处理上一条消息，新消息已进入队列。", [{"event": "input_queued", "input": user_input}])
        return self._run_claimed(user_id, session_id, user_input)

    def drain_next(self, user_id: str, session_id: str) -> AgentResult | None:
        """Process one queued user input after the active request has completed."""
        queued = self.store.claim_next_input(user_id, session_id)
        return self._run_claimed(user_id, session_id, queued) if queued is not None else None

    def _run_claimed(self, user_id: str, session_id: str, user_input: str) -> AgentResult:
        session = self.store.snapshot(user_id, session_id)
        outcome = "failed"
        started = monotonic()
        trace: list[dict[str, Any]] = []
        try:
            remembered = None
            session["messages"].append({"role": "user", "content": user_input})
            schemas = self.tools.schemas()

            for turn in range(1, self.max_turns + 1):
                # 每轮都重新组装 Context：记忆/摘要/最近消息会影响模型下一步决策。
                memories = self.store.recall(user_id, user_input)
                fixed = estimate(schemas) + estimate({"role": "system", "content": SYSTEM_PROMPT})
                fixed += sum(min(estimate(item), self.input_budget // 5)
                             for item in (memories, session["summary"], session["tool_facts"]))
                compress(session, self.client, trace, self.recent_messages, self.input_budget, fixed)
                try:
                    messages, cost = build_context(SYSTEM_PROMPT, session, memories, self.input_budget, schemas)
                except ValueError as exc:
                    if turn == 1:
                        session = self.store.snapshot(user_id, session_id)
                    return AgentResult(session_id, str(exc), trace + [{"event": "budget_error"}])
                if turn == 1:
                    remembered = self._explicit_memory(user_id, user_input)
                request = {"event": "llm_request", "turn": turn, "message_count": len(messages),
                           "estimated_input_tokens": cost}
                trace.append(request)

                def emit(chunk):
                    if "first_text_ms" not in request:
                        request["first_text_ms"] = round((monotonic() - started) * 1000)
                    self.on_text(chunk)

                try:
                    if self.on_text:
                        reply = self.client.stream_chat(messages, schemas, emit)
                    else:
                        reply = self.client.chat(messages, schemas)
                except Exception as exc:
                    partial = "first_text_ms" in request
                    request["decision"] = "aborted"
                    error = {"event": "llm_error", "error": str(exc), "partial_output": partial}
                    prefix = "输出中断，已显示的文字不完整" if partial else "模型调用失败"
                    return AgentResult(session_id, f"{prefix}：{exc}", trace + [error])

                # 仅记录响应中可验证的动作，避免把推测的理由写入日志。
                request["decision"] = "call_tools" if reply.tool_calls else "answer"
                request["selected_tools"] = [call.name for call in reply.tool_calls]
                if reply.tool_calls and reply.content:
                    request["public_note"] = reply.content[:200]
                if not reply.tool_calls:
                    # 没有工具调用即为最终回答，结束本轮 Agent Loop。
                    answer = reply.content or (f"我已记住：{remembered}" if remembered else "已完成。")
                    session["messages"].append({"role": "assistant", "content": answer})
                    outcome = "completed"
                    return AgentResult(session_id, answer, trace)

                self.store.tool_phase(user_id, session_id, True)
                group = [{
                    "role": "assistant", "content": reply.content or "",
                    "tool_calls": [
                        {"id": c.id, "type": "function", "function": {
                            "name": c.name, "arguments": json.dumps(c.arguments, ensure_ascii=False)
                        }} for c in reply.tool_calls
                    ],
                }]
                for call in reply.tool_calls:
                    try:
                        # 工具异常会转成 tool result 回传给模型，而不是让整个 Agent 崩溃。
                        result: Any = self.tools.execute(call.name, call.arguments, {"user_id": user_id, "session_id": session_id})
                        trace.append({"event": "tool_success", "tool": call.name, "tool_call_id": call.id,
                                      "arguments": call.arguments, "result": result})
                    except Exception as exc:
                        result = {"error": str(exc)}
                        trace.append({"event": "tool_error", "tool": call.name, "tool_call_id": call.id,
                                      "error": str(exc)})
                    group.append({"role": "tool", "tool_call_id": call.id, "content": compact_result(result)})
                session["messages"].extend(group)
                self.store.tool_phase(user_id, session_id, False)

            outcome = "limit"
            return AgentResult(session_id, "工具调用轮次已达到上限，请缩小问题后重试。", trace, stopped_by_limit=True)
        finally:
            # 无论成功、失败还是达到轮次上限，都释放 session，保证排队消息可继续执行。
            self.store.finish_session(user_id, session_id, session, outcome)

    def _explicit_memory(self, user_id: str, text: str) -> str | None:
        match = re.match(r"\s*(?:请)?记住[：:,，\s]*(.+)", text)
        if match:
            memory = match.group(1).strip("。！! ")
            if memory:
                self.store.remember(user_id, memory)
                return memory
        return None
