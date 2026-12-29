from __future__ import annotations

import json
from copy import deepcopy
from tempfile import NamedTemporaryFile
from pathlib import Path
from threading import RLock
from typing import Any, Callable


def session_key(user_id: str, session_id: str) -> str:
    # Keep V2 keys for ordinary IDs, encode ambiguous pairs separately.
    if ":" in user_id or ":" in session_id:
        return "pair-" + json.dumps([user_id, session_id]).encode().hex()
    return f"{user_id}:{session_id}"


class JsonStore:
    """Inspectable local persistence. Every session key is scoped by user and session."""

    def __init__(self, path: str | Path = "data/agent_state.json") -> None:
        self.path = Path(path)
        self.lock = RLock()
        self.on_event: Callable[[str, str, dict], None] | None = None
        self.data: dict[str, Any] = {"sessions": {}, "user_memories": {}, "todos": {}}
        if self.path.exists():
            self.data.update(json.loads(self.path.read_text(encoding="utf-8")))
            # 单进程重启后旧执行者已消失。写操作可能已生效，不能自动重放。
            for old_key, session in list(self.data["sessions"].items()):
                key = session_key(session["user_id"], session["session_id"])
                if key != old_key:
                    self.data["sessions"][key] = self.data["sessions"].pop(old_key)
                    if old_key in self.data["todos"]:
                        self.data["todos"][key] = self.data["todos"].pop(old_key)
                if session.get("status") in ("busy", "running", "waiting_tool"):
                    session.setdefault("events", []).append({
                        "type": "run_interrupted", "input": session.get("active_input"),
                        "message": "上次执行被中断，请先核对已有操作。"})
                    session.update(status="idle", last_run="interrupted", active_input=None)
                    messages = session["messages"]
                    for i in reversed(range(len(messages))):
                        calls = messages[i].get("tool_calls")
                        if calls:
                            if {c["id"] for c in calls} != {m.get("tool_call_id") for m in messages[i+1:]}:
                                del messages[i:]
                            break
                        if messages[i]["role"] != "tool":
                            break

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = NamedTemporaryFile("w", encoding="utf-8", dir=self.path.parent, delete=False)
        staging = Path(tmp.name)
        try:
            with tmp:
                json.dump(self.data, tmp, ensure_ascii=False, indent=2)
            staging.replace(self.path)
        finally:
            staging.unlink(missing_ok=True)

    def session(self, user_id: str, session_id: str) -> dict[str, Any]:
        # session 短期上下文的隔离边界：同一 user 的不同窗口也不会串数据。
        key = session_key(user_id, session_id)
        with self.lock:
            session = self.data["sessions"].setdefault(key, {"user_id": user_id, "session_id": session_id, "summary": "", "messages": []})
            # Migration defaults for data written by v1.
            session.setdefault("status", "idle")
            session.setdefault("pending_inputs", [])
            session.setdefault("events", [])
            return session

    def save_session(self, session: dict[str, Any]) -> None:
        with self.lock:
            self.data["sessions"][session_key(session["user_id"], session["session_id"])] = session
            self._save()

    def claim_session(self, user_id: str, session_id: str, user_input: str) -> bool:
        """Claim an idle session; otherwise persist the new message in its FIFO queue."""
        with self.lock:
            session = self.session(user_id, session_id)
            if session["status"] != "idle" or session["pending_inputs"]:
                # FIFO 队列仅保存用户输入；执行时再按当时最新 Context 调用模型。
                session["pending_inputs"].append(user_input)
                self._save()
                return False
            session.update(status="running", active_input=user_input)
            self._save()
            return True

    def snapshot(self, user_id: str, session_id: str) -> dict:
        with self.lock:
            source = self.session(user_id, session_id)
            return deepcopy({k: source.get(k, []) for k in ("messages", "summary", "tool_facts")})

    def tool_phase(self, user_id: str, session_id: str, waiting: bool) -> None:
        with self.lock:
            self.session(user_id, session_id)["status"] = "waiting_tool" if waiting else "running"
            self._save()

    def finish_session(self, user_id: str, session_id: str, history=None, outcome="completed") -> None:
        with self.lock:
            session = self.session(user_id, session_id)
            # 只合并本轮历史，保留并发到达的输入和任务事件。
            if history is not None:
                session.update(history)
            session.update(status="idle", last_run=outcome, active_input=None)
            self._save()

    def claim_next_input(self, user_id: str, session_id: str) -> str | None:
        with self.lock:
            session = self.session(user_id, session_id)
            if session["status"] != "idle" or not session["pending_inputs"]:
                return None
            value = session["pending_inputs"].pop(0)
            session.update(status="running", active_input=value)
            self._save()
            return value

    def add_event(self, user_id: str, session_id: str, event: dict[str, Any]) -> None:
        with self.lock:
            self.session(user_id, session_id)["events"].append(event)
            self._save()
        if self.on_event:
            self.on_event(user_id, session_id, event)

    def list_events(self, user_id: str, session_id: str, clear: bool = False) -> list[dict[str, Any]]:
        with self.lock:
            events = list(self.session(user_id, session_id)["events"])
            if clear and events:
                self.session(user_id, session_id)["events"] = []
                self._save()
            return events

    def remember(self, user_id: str, text: str) -> None:
        # 长期记忆只按 user_id 索引，因此可以跨 session 共享。
        with self.lock:
            memories = self.data["user_memories"].setdefault(user_id, [])
            if text not in memories:
                memories.append(text)
                self._save()

    def recall(self, user_id: str, query: str, top_k: int = 3) -> list[str]:
        # 第一/二版采用可解释的字符匹配；生产版可替换为 embedding 语义检索。
        characters = {ch.lower() for ch in query if not ch.isspace()}
        memories = self.data["user_memories"].get(user_id, [])
        ranked = sorted(memories, key=lambda item: sum(ch.lower() in characters for ch in item), reverse=True)
        return ranked[:top_k]

    def add_todo(self, user_id: str, session_id: str, task: str) -> dict[str, Any]:
        with self.lock:
            key = session_key(user_id, session_id)
            todos = self.data["todos"].setdefault(key, [])
            item = {"id": len(todos) + 1, "task": task, "done": False}
            todos.append(item)
            self._save()
            return item

    def list_todos(self, user_id: str, session_id: str) -> list[dict[str, Any]]:
        return self.data["todos"].get(session_key(user_id, session_id), [])
