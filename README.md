# Minimal Agent Runtime V3（Python + DeepSeek）

一个不依赖 LangGraph、OpenHands、OpenClaw 等 Agent 框架的最小可用 Agent。Agent 的主循环、工具注册与执行、session 管理、context 组装、记忆和状态持久化均由本项目代码实现；DeepSeek 仅负责基于上下文和工具 Schema 做模型推理。

**代码链接**：[GitHub · a1643859813/-Agent](https://github.com/a1643859813/-Agent)

**README**：[运行方式](#运行方式) · [系统设计](#系统设计) · [Memory 的召回时机与放置方式](#context-与-memory-设计) · [测试](#测试)

**开发记录**：[AI Prompt 与问题解决记录](AI_PROMPT_AND_NOTES.md)

**架构设计题**：[第 4 题：Agent 的幂等性与重试设计](ARCHITECTURE_DESIGN.md)

> 请勿将真实 API Key 写入代码或提交到 GitHub。运行时从环境变量或本地 `.env` 读取，仓库只提供 [.env.example](.env.example) 配置模板。

## 功能概览

- 真实 DeepSeek OpenAI-compatible Chat Completions API，默认模型为 `deepseek-v4-flash`。
- 自建 Agent Loop：用户输入 → 模型直接回答或请求工具 → 本地执行工具 → 将工具结果回传模型 → 最终回答。
- 工具注册中心：每个工具都有名称、描述和 JSON Schema；内置 `calculator`、离线 mock `search`、会话隔离的 `todo`，并支持异步 `background_search` / `task_control`。
- 用户和会话隔离：以 `(user_id, session_id)` 保存短期会话和待办，用户 A 的两个窗口互不影响。
- 显式长期记忆、最近消息窗口、结构化摘要、最大工具轮次限制和工具/模型异常处理。
- 每次请求提供结构化 trace；同一 session 忙碌时，新输入进入 FIFO 队列。
- 异步任务立即返回 `task_id`，完成、失败或取消后把事件写入所属 session；查询与取消均受 user/session 权限约束。

## 目录结构

```text
main.py                  # 命令行入口
src/
  runtime.py             # Agent Loop、工具调用、执行状态和排队
  context.py             # 输入预算、按轮次压缩和工具结果精简
  llm.py                 # DeepSeek 客户端、function-call / JSON 调用解析
  tools.py               # 工具定义、Schema 注册、参数校验与执行
  store.py               # 本地 JSON 持久化、session、memory、todo
  tasks.py               # 异步任务、完成事件和协作式取消
tests/                   # 离线测试、回归矩阵和真实 API 回归测试
data/agent_state.json    # 运行时自动生成的本地状态（不提交）
```

## 运行方式

### 1. 环境要求

- Python 3.10+。
- 可访问 DeepSeek API 的 API Key。
- 主程序和测试仅依赖 Python 标准库，无需安装第三方包。

### 2. 配置真实 API

首次运行时复制示例。已有 `.env` 的用户可以直接沿用原配置，跳过复制。

```powershell
Copy-Item .env.example .env
```

编辑 `.env`，填写自己的 Key；不要提交该文件：

```dotenv
DEEPSEEK_API_KEY=
DEEPSEEK_BASE_URL=https://api.deepseek.com
DEEPSEEK_MODEL=deepseek-v4-flash
AGENT_STREAM=1
AGENT_INPUT_BUDGET=8192
```

### 3. 启动

```powershell
python main.py
```

程序会依次询问 `user id` 和 `session id`。例如，在 `user-a/window-1` 中添加待办，在 `user-a/window-2` 中添加另一条待办，两组数据彼此隔离。输入 `/quit` 或 `/exit` 退出。

可尝试：

```text
必须使用 calculator 工具计算 (12+8)/2
添加待办：准备周报
列出我的待办
记住：我偏好 Java 示例
/session window-2
列出我的待办
/session window-1
使用 background_search 搜索 Agent，延迟 2 秒
```

## 系统设计

```mermaid
flowchart TD
    CLI["main.py · 输入或切换会话"] --> Claim{"JsonStore.claim_session"}
    Claim -->|忙碌或有积压| Queue["FIFO · pending_inputs"]
    Queue -->|空闲后 drain_next| Run
    Claim -->|空闲| Run["AgentRuntime · 获取历史快照并追加输入"]
    Run --> Budget["召回用户记忆并估算输入预算"]
    Budget --> Compress["按需压缩历史轮次 · 对话摘要与工具记录"]
    Compress --> Context{"完整当前轮能否放入预算"}
    Context -->|超限| Finish
    Context -->|可以| Client["DeepSeekClient · SSE 或整包回复"]
    Client --> Parse{"解析模型响应"}
    Parse -->|回答或错误| Finish["保存历史和本次结果 · 恢复 idle"]
    Parse -->|工具调用| Tools["waiting_tool · ToolRegistry.execute"]
    Tools --> Sync["calculator / search / todo"]
    Tools --> Async["background_search / task_control"]
    Sync --> Group["合并调用与结果 · 恢复 running"]
    Async -->|任务 ID 或状态| Group
    Async -.-> Worker["后台线程池"]
    Worker --> Events["保存所属会话事件"]
    Events --> Notify["当前窗口即时显示 · 其他窗口切回后显示"]
    Group --> Limit{"已达轮次上限"}
    Limit -->|否| Budget
    Limit -->|是| Finish
```

### Agent Runtime 与工具循环

`AgentRuntime.run()` 先占用目标 session，然后把用户消息写入该 session 的短期历史。每一轮根据当前 context 调用 `DeepSeekClient.stream_chat()` 或 `chat()`：

1. 模型无 `tool_calls` 时，返回模型文本作为最终回答；
2. 模型有 `tool_calls` 时，Runtime 通过 `ToolRegistry` 查找工具、按 JSON Schema 做必填参数和枚举校验，并在本地执行；
3. 工具结果（或工具异常）以 `role=tool` 追加回 session；Runtime 带着结果进入下一轮，让模型决定继续调用还是回答；
4. 达到 `max_turns`（默认 5）则停止，防止错误调用形成无限循环。

命令行默认使用 SSE 流式输出。客户端按索引合并工具参数分片，收到完整结束标记后才解析原生调用。中途断流会返回错误。trace 的 `first_text_ms` 记录从请求开始到每轮首段可见文字的毫秒数，包含前面轮次和工具的耗时。设置 `AGENT_STREAM=0` 可改用整包回复，该模式也兼容 Markdown JSON 工具调用。

每轮的 `llm_request` 会记录 `decision`（回答、调用工具或中断）与成功解析后的 `selected_tools`。工具执行事件携带 `tool_call_id`，可与会话中的工具结果对应。若模型在工具调用时附带公开说明，`public_note` 最多保留前 200 个字符。Flash 默认关闭思考模式，项目不保存内部推理。流式输出中断时，终端会提示文字不完整，已输出的片段不会写入助手历史。请先核对已执行的工具，再决定是否重试。

### Session、并发与异步任务

同一状态文件只运行一个进程，使用 `/session ID` 在窗口之间切换。JsonStore 启动时加载 `data/agent_state.json`，写入时通过同目录临时文件原子替换。

- 同一用户的不同窗口使用不同 session，短期消息、摘要和 todo 不串数据；
- 会话按 `idle → running → waiting_tool → running → idle` 切换。最后一次执行的结果记录在 `last_run`。运行中或仍有积压时，新输入排入 FIFO，CLI 用 `drain_next()` 消费。
- 重启时将遗留的忙碌会话恢复为空闲，留下中断提示。已执行的操作可能生效，请先核对。系统保留队列，不自动重放被中断的请求。
- 后台事件先落盘，再通知当前窗口。其他窗口的事件会等到切回后显示。工作线程和任务查询表只在进程内有效，重启后无法继续运行旧任务。
- `background_search` 在后台线程运行并即时返回 `task_id`；完成事件只写入创建它的 session。`task_control` 不能跨 user/session 查询或取消任务，取消采用协作式取消信号。

## Context 与 Memory 设计

### 短期上下文与压缩

每轮模型调用都重新组装 context，顺序固定为：

```text
System Prompt
→ 与当前请求相关的长期记忆
→ 结构化 session 摘要（如有）
→ 早期工具记录（如有）
→ 当前 session 最近消息与工具结果
```

每轮估算系统提示、工具 Schema、历史与候选记忆的输入开销。默认预算为 8192，按中文字符、英文片段和 JSON 符号估算，实际用量以模型计费为准。未达到阈值时保留全部未压缩消息。超过预算或超过 20 条消息时，保留约 10 条最近消息，按用户轮次切分，完整保留当前输入、调用和对应结果。当前轮单独超限时返回预算错误。

旧对话用模型提取目标、结论、未完成项和偏好，失败或摘要输入过长时改用文本摘录。工具单独处理，长结果保留关键字段和预览，历史保留最近 8 条工具记录。预算紧张时记忆、摘要、工具记录可能被截短或省略。压缩会丢失原文，待办仍可通过工具查询。

### 长期 Memory：写入、召回与放置

- **写入时机**：只在用户明确表达“记住……”时写入，避免 Agent 从普通闲聊中错误抽取偏好或敏感信息。
- **隔离范围**：长期记忆以 `user_id` 为键，能跨该用户的多个 session 使用，但不会泄漏到其他用户。
- **召回时机**：每次 Agent 组装模型 context 时，使用当前用户输入对该用户记忆做字符重叠排序，取前 3 条。当前版本以可解释、易测试的关键词 Top-K 实现；生产环境可替换为 embedding 检索、重排和置信度阈值。
- **放置方式**：召回内容作为独立的 system message 放在 system prompt 之后、session 摘要之前，并标注当前用户指令优先。这既让模型可以利用跨窗口偏好，又避免长期记忆覆盖当前请求。

## 测试

### 离线测试

显式关闭真实接口测试，不消耗 API 额度：

```powershell
$env:RUN_DEEPSEEK_REGRESSION='0'
python -m unittest discover -s tests -v
```

V3 共 117 条离线测试，其中 17 条 [新增用例](tests/test_v3.py) 覆盖多轮追问、预算、决策记录、异常参数、断流、队列恢复和异步通知等。默认发现 122 条测试，跳过 5 条付费测试。

### 真实 DeepSeek API 回归测试

会消耗少量 API 额度，仅在确认 `.env` 有有效 Key 后运行：

```powershell
$env:RUN_DEEPSEEK_REGRESSION='1'
python -m unittest discover -s tests -p test_deepseek_regression.py -v
```

这 5 条用例走真实流式接口，验证直接回答、计算器、实际新增待办、多轮计算追问，以及收到首个真实文本分片后主动中断消费并在同一会话重新提问。测试使用临时状态文件。测试结束后在 PowerShell 执行 `Remove-Item Env:RUN_DEEPSEEK_REGRESSION`，恢复默认离线模式。

## 安全与提交说明

- 不提交 `.env`、API Key、`data/agent_state.json`、`__pycache__` 或临时文件。
- `calculator` 使用 AST 白名单，而非 `eval`，只允许四则运算、括号和负号。
- 搜索工具为 mock 数据，方便离线测试；真实 LLM API 仍用于 Agent 决策与 function calling。
