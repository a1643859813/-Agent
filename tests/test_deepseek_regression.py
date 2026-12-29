"""Optional paid regression tests. They run only when RUN_DEEPSEEK_REGRESSION=1."""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from main import load_dotenv
from src.llm import DeepSeekClient
from src.runtime import AgentRuntime
from src.store import JsonStore
from src.tools import build_default_registry

load_dotenv()
RUN = os.getenv("RUN_DEEPSEEK_REGRESSION") == "1"


@unittest.skipUnless(RUN, "Set RUN_DEEPSEEK_REGRESSION=1 to call the paid DeepSeek API.")
class DeepSeekRegressionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = JsonStore(Path(self.temp.name) / "state.json")
        self.chunks = []
        self.app = AgentRuntime(DeepSeekClient(), self.store, build_default_registry(self.store),
                                on_text=self.chunks.append)

    def check_reply(self, result):
        self.assertFalse(result.stopped_by_limit)
        self.assertFalse(any(i["event"].endswith("_error") for i in result.trace), result.trace)
        self.assertTrue("".join(self.chunks).endswith(result.answer))
        self.assertTrue(result.answer.strip())
        self.assertEqual(result.trace[-1]["decision"], "answer")
        self.assertIn("first_text_ms", result.trace[-1])
        self.chunks.clear()

    def tearDown(self):
        self.temp.cleanup()

    def test_01_direct_reply(self):
        result = self.app.run("regression", "direct", "用一句话介绍你自己，不要调用工具。")
        self.check_reply(result)
        self.assertFalse(any(item["event"] == "tool_success" for item in result.trace))

    def test_02_calculator_selection(self):
        result = self.app.run("regression", "calculator", "必须使用 calculator 工具计算 (12+8)/2。")
        self.check_reply(result)
        self.assertTrue(any(item.get("tool") == "calculator" and item.get("result") == {"result": 10}
                            for item in result.trace))

    def test_03_todo_selection(self):
        result = self.app.run("regression", "todo", "必须使用 todo 工具添加待办：准备周报。")
        self.check_reply(result)
        self.assertEqual([i["task"] for i in self.store.list_todos("regression", "todo")], ["准备周报"])

    def test_04_tool_followup(self):
        first = self.app.run("regression", "math", "用 calculator 计算 17 乘 19，只回复数字。")
        self.check_reply(first)
        self.assertIn("323", first.answer)
        self.assertEqual(first.trace[0]["selected_tools"], ["calculator"])
        follow = self.app.run("regression", "math", "用 calculator 把上次结果加 8，只回复数字。")
        self.check_reply(follow)
        self.assertTrue(any(i.get("tool") == "calculator" and i.get("result") == {"result": 331}
                            for i in follow.trace))
        self.assertIn("331", follow.answer)

    def test_05_interrupt_and_resume(self):
        # 在收到真实首个文本分片时模拟消费端断开，随后在相同会话发起新请求。
        def disconnect(chunk):
            raise ConnectionError("test consumer disconnected")

        self.app.on_text = disconnect
        failed = self.app.run("regression", "resume", "请用一句话介绍春天。")
        self.assertTrue(failed.trace[-1].get("partial_output"), failed.trace)
        session = self.store.session("regression", "resume")
        self.assertEqual(session["status"], "idle")
        self.assertFalse(any(m["role"] == "assistant" for m in session["messages"]))
        self.app.on_text = self.chunks.append
        self.check_reply(self.app.run("regression", "resume", "只回复 OK。"))
