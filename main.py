from __future__ import annotations

import os
from pathlib import Path

from src.llm import DeepSeekClient
from src.runtime import AgentRuntime
from src.store import JsonStore
from src.tasks import AsyncTaskManager
from src.tools import build_default_registry


def load_dotenv(path: str = ".env") -> None:
    # 不依赖第三方 dotenv 包，直接把 .env 的键值写入当前进程环境。
    if not Path(path).exists():
        return
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip())


def main():
    load_dotenv()
    store = JsonStore()
    print("Agent Runtime V3  |  /quit 退出  /session ID 切换会话")
    user = input("user id [user-a]: ").strip() or "user-a"
    window = input("session id [window-1]: ").strip() or "window-1"
    budget = int(os.getenv("AGENT_INPUT_BUDGET", "8192"))
    stream = os.getenv("AGENT_STREAM", "1") == "1"
    manager = AsyncTaskManager(store)

    def notify(owner, sid, event):
        if (owner, sid) == (user, window):
            show_events(sid)

    def show_events(sid):
        for event in store.list_events(user, sid, clear=True):
            print(f"\n[{sid}] {event}", flush=True)

    def emit(chunk):
        print(chunk, end="", flush=True)

    def display(result):
        if not any("first_text_ms" in item for item in result.trace):
            print(result.answer, end="")
        elif result.stopped_by_limit or result.trace[-1]["event"] in ("llm_error", "budget_error"):
            print("\n" + result.answer, end="")
        print("\ntrace>", result.trace)

    store.on_event = notify
    app = AgentRuntime(DeepSeekClient(), store, build_default_registry(store, manager),
                       input_budget=budget, on_text=emit if stream else None)
    try:
        while True:
            show_events(window)
            while (queued := app.drain_next(user, window)) is not None:
                display(queued)
            query = input(f"[{window}] you> ").strip()
            if query in {"/quit", "/exit"}:
                break
            if query.startswith("/session "):
                window = query.split(maxsplit=1)[1]
            elif query:
                print("agent> ", end="", flush=True)
                display(app.run(user, window, query))
    except (EOFError, KeyboardInterrupt):
        print()
    finally:
        manager.shutdown()


if __name__ == "__main__":
    main()
