import json
import tempfile
import unittest
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

from src.context import compact_result
from src.llm import DeepSeekClient, StructuredSummary, ToolCallParser
from src.runtime import AgentRuntime
from src.store import JsonStore
from src.tasks import AsyncTaskManager
from src.tools import build_default_registry
from src.types import LLMReply, ToolCall
from test_runtime import FakeClient


def stream(*deltas, finish="stop"):
    chunks = [*deltas, {}]
    frames = [{"choices": [{"delta": d, "finish_reason": finish if i == len(deltas) else None}]}
              for i, d in enumerate(chunks)]
    return BytesIO(b"".join(b"data: " + json.dumps(f).encode() + b"\n\n" for f in frames)
                   + b"data: [DONE]\n\n")


class V3Tests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "state.json"
        self.store = JsonStore(self.path)
        self.client = FakeClient([LLMReply("ok")] * 20)
        self.app = AgentRuntime(self.client, self.store, build_default_registry(self.store))

    def ask(self, query):
        return self.app.run("a", "one", query)

    def test_trace_records_visible_tool_selection(self):
        self.client.replies.insert(0, LLMReply("查询待办", [ToolCall("t1", "todo", {"action": "list"})]))
        request, tool, final = self.ask("待办有哪些？").trace
        self.assertEqual(request["decision"], "call_tools")
        self.assertEqual(request["selected_tools"], ["todo"])
        self.assertEqual(request["public_note"], "查询待办")
        self.assertEqual(tool["tool_call_id"], "t1")
        self.assertEqual(final["decision"], "answer")

    def test_reject_duplicate_ids(self):
        call = {"id": "x", "function": {"name": "todo", "arguments": '{"action":"list"}'}}
        with self.assertRaises(ValueError):
            ToolCallParser.parse({"tool_calls": [call, call]})

    def test_reject_non_object_arguments(self):
        with self.assertRaises(ValueError):
            ToolCallParser.parse({"tool_calls": [{"id": "x", "function": {"name": "todo", "arguments": "[]"}}]})

    def test_summary_array_validation(self):
        with self.assertRaises(ValueError):
            StructuredSummary.normalise('{"goals":"finish"}')

    @patch("urllib.request.urlopen")
    def test_conflicting_fragments_do_not_execute(self, urlopen):
        urlopen.return_value = stream(
            {"tool_calls": [{"index": 0, "id": "a", "function": {"name": "todo",
                "arguments": '{"action":"add","task":"x"}'}}]},
            {"tool_calls": [{"index": 0, "id": "b"}]}, finish="tool_calls")
        self.app.client = DeepSeekClient(api_key="dummy")
        self.app.on_text = lambda chunk: None
        result = self.ask("add")
        self.assertEqual(result.trace[0]["decision"], "aborted")
        self.assertFalse(self.store.list_todos("a", "one"))

    def test_followup_after_ten_messages(self):
        self.ask("代号是石榴")
        for i in range(7):
            self.ask(str(i))
        self.ask("代号是什么？")
        self.assertEqual(self.client.requests[-1][1]["content"], "代号是石榴")

    def test_multi_tool_followup_and_fallback(self):
        self.app.recent_messages = 2
        self.client.replies.insert(0, LLMReply(tool_calls=[
            ToolCall("c1", "calculator", {"expression": "6*7"}),
            ToolCall("c2", "todo", {"action": "add", "task": "review"})]))
        self.ask("算一下并添加待办")
        group = self.client.requests[-1][-3:]
        self.assertEqual([c["id"] for c in group[0]["tool_calls"]], ["c1", "c2"])
        self.assertEqual([m["tool_call_id"] for m in group[1:]], ["c1", "c2"])
        self.ask("刚才算出来多少？")
        messages = self.client.requests[-1]
        self.assertFalse(any(m["role"] == "tool" for m in messages))
        facts = self.store.session("a", "one")["tool_facts"]
        self.assertEqual(json.loads(facts[0]["output"])["result"], 42)
        self.assertIn("review", str(messages))

    def test_large_result_keeps_task_identity(self):
        result = json.loads(compact_result({"task_id": "t1", "status": "running", "data": "中" * 9000}))
        self.assertEqual(result["task_id"], "t1")
        self.assertTrue(result["truncated"])

    def test_token_pressure_before_count_limit(self):
        self.app.input_budget = 2000
        self.ask("中" * 950)
        result = self.ask("文" * 950)
        self.assertEqual(result.trace[0]["event"], "structured_summary")
        self.assertLessEqual(result.trace[-1]["estimated_input_tokens"], 2000)
        self.assertEqual(self.client.requests[-1][-1]["content"], "文" * 950)

    def test_oversized_user_input_rejected(self):
        self.assertEqual(self.ask("记住" + "中" * 20000).trace[-1]["event"], "budget_error")
        self.assertEqual(self.store.recall("a", "中"), [])
        self.assertFalse(self.client.requests)
        self.assertEqual(self.ask("hello").answer, "ok")

    def test_negative_memory_instruction(self):
        self.ask("不要记住我的信息")
        self.assertEqual(self.store.recall("a", "信息"), [])

    def test_failed_model_releases_session(self):
        self.client.replies.clear()
        self.assertEqual(self.ask("hi").trace[-1]["event"], "llm_error")
        self.client.replies.append(LLMReply("ready"))
        self.assertEqual(self.ask("retry").answer, "ready")

    def test_cli_window_switch(self):
        from main import main
        with (patch("main.JsonStore", return_value=self.store),
              patch("main.DeepSeekClient", return_value=self.client),
              patch.dict("os.environ", {"AGENT_STREAM": "0"}), patch("builtins.print"),
              patch("builtins.input", side_effect=["a", "one", "first", "/session two", "second", "/quit"])):
            main()
        self.assertNotIn("first", str(self.client.requests[-1]))
        self.assertEqual(self.store.session("a", "two")["messages"][0]["content"], "second")

    def test_restart_fifo_without_replaying_interrupted_input(self):
        self.store.claim_session("a", "one", "add todo")
        self.store.tool_phase("a", "one", True)
        self.ask("second")
        recovered = JsonStore(self.path)
        self.assertEqual(recovered.list_events("a", "one")[0]["type"], "run_interrupted")
        self.assertFalse(recovered.claim_session("a", "one", "third"))
        self.assertEqual(recovered.claim_next_input("a", "one"), "second")
        recovered.finish_session("a", "one")
        self.assertEqual(recovered.claim_next_input("a", "one"), "third")

    def test_events_during_run(self):
        received = []
        self.store.on_event = lambda u, s, e: received.append((u, s, e["type"]))
        manager = AsyncTaskManager(self.store)
        self.addCleanup(manager.shutdown)
        self.store.claim_session("a", "one", "wait")
        history = self.store.snapshot("a", "one")
        manager.submit("a", "one", "example", lambda cancel: 42)
        manager.shutdown()
        self.store.finish_session("a", "one", history)
        self.assertEqual(received, [("a", "one", "task_completed")])
        self.assertEqual(self.store.list_events("a", "one")[0]["result"], 42)
        self.assertFalse(self.store.list_events("a", "two"))

    @patch("urllib.request.urlopen")
    def test_stream_tool_fragments(self, urlopen):
        urlopen.side_effect = [
            stream({"tool_calls": [{"index": 0, "id": "call", "function": {
                "name": "calculator", "arguments": '{"exp'}}]},
                   {"tool_calls": [{"index": 0, "function": {"arguments": 'ression":"2+3"}'}}]},
                   finish="tool_calls"),
            stream({"content": "答案"}, {"content": "是5"})]
        chunks = []
        self.app.client = DeepSeekClient(api_key="dummy")
        self.app.on_text = chunks.append
        result = self.ask("2+3")
        self.assertEqual(chunks, ["答案", "是5"])
        self.assertEqual(result.answer, "答案是5")
        self.assertIn("first_text_ms", result.trace[-1])
        sent = json.loads(urlopen.call_args.args[0].data)
        self.assertTrue(sent["stream"])
        self.assertEqual(sent["messages"][-1]["tool_call_id"], "call")

    @patch("urllib.request.urlopen")
    def test_incomplete_stream_never_runs_tool(self, urlopen):
        urlopen.return_value = BytesIO(stream({"tool_calls": [{"index": 0, "id": "a",
            "function": {"name": "todo", "arguments": '{"action":"add","task":"x"}'}}]},
            finish="tool_calls").getvalue().split(b"[DONE]")[0])
        self.app.client = DeepSeekClient(api_key="dummy")
        self.app.on_text = lambda text: None
        self.assertEqual(self.ask("add").trace[-1]["event"], "llm_error")
        self.assertFalse(self.store.list_todos("a", "one"))
        self.assertEqual(self.store.session("a", "one")["last_run"], "failed")
        self.assertEqual(self.store.session("a", "one")["status"], "idle")
