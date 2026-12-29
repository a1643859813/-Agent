# Minimal Agent Runtime

用 Python 标准库实现的命令行 Agent，不依赖现成的 Agent 框架。DeepSeek 根据对话和工具 Schema 决定直接回答还是调用工具；本地 Runtime 负责执行工具、回传结果、管理会话和控制循环。

**Python 3.10+ · 5 个工具 · 117 条离线测试通过 · 5 条真实 API 测试通过**（开发阶段验证，真实接口测试默认关闭）

[快速开始](#快速开始) · [运行示例](#运行示例) · [系统设计](#系统设计) · [Memory 召回与放置](#memory-召回与放置) · [测试与验证](#测试)

**提交材料**：[AI Prompt 与问题解决记录](AI_PROMPT_AND_NOTES.md) · [架构设计第 4 题：Agent 的幂等性与重试设计](ARCHITECTURE_DESIGN.md)

## 核心功能

- **多轮工具调用**：支持直接回答、连续调用工具和基于上次结果追问。终端输出每轮决策、工具参数、结果和异常。
- **会话隔离与记忆**：同一用户可切换多个会话。对话和待办按会话隔离，明确要求记住的偏好可跨会话召回。
- **长对话与后台任务**：按完整轮次压缩旧消息，单独保留工具记录。后台搜索返回任务编号，支持查询、取消和完成通知。

## 系统架构

一次请求由 `AgentRuntime` 串起。模型决定下一步，工具在本地执行；后台任务完成后，结果回到发起任务的会话。

```mermaid
flowchart TB
    CLI(["命令行 · main.py<br/>用户输入 / 会话切换 / 流式输出"])
    CLI <-->|请求与回复| RT

    subgraph Loop["01　AgentRuntime · 每次请求最多 5 轮"]
        RT["会话调度<br/>排队 / 释放 / 调用追踪"]
        CTX["上下文组装<br/>记忆召回 / 按轮压缩"]
        LLM["DeepSeekClient<br/>模型请求 / 响应解析"]
        RT --> CTX
        CTX -->|消息 + 工具 Schema| LLM
        LLM -->|最终回答| RT
    end

    subgraph Tools["02　工具执行"]
        REG["ToolRegistry<br/>参数校验 / 工具分发"]
        SYNC["同步工具<br/>calculator · search · todo"]
        ASYNC["AsyncTaskManager<br/>background_search · task_control"]
        REG --> SYNC
        REG --> ASYNC
    end

    DB[("03　JsonStore · 本地持久化<br/>用户级：长期记忆<br/>会话级：历史、摘要、待办、队列与事件")]
    LLM -->|工具调用| REG
    REG -->|结果、错误或任务 ID| CTX
    RT <-->|会话状态| DB
    ASYNC -.->|完成、失败或取消事件| DB

    classDef entry fill:#172B4D,stroke:#172B4D,color:#FFFFFF
    classDef core fill:#EAF2FF,stroke:#5485CF,color:#173B70
    classDef tool fill:#E5F7F1,stroke:#31967E,color:#104F44
    classDef data fill:#FFF3DC,stroke:#C78A2F,color:#68400B
    class CLI entry
    class RT,CTX,LLM core
    class REG,SYNC,ASYNC tool
    class DB data
```

**实线**表示请求处理和状态读写，**虚线**表示异步通知。以后台搜索为例，当前轮先拿到 `task_id`，无需等待搜索结束。任务完成后，当前窗口即时显示通知；其他窗口的通知在切回时显示。

## 快速开始

安装 Python 3.10 或更高版本即可，无需安装第三方包。没有 API Key 也可以直接[运行离线测试](#测试)。

在仓库根目录打开 PowerShell。首次运行时复制配置模板，已有 `.env` 则跳过此步：

```powershell
Copy-Item .env.example .env
```

在本地 `.env` 中填写 `DEEPSEEK_API_KEY`，也可以通过环境变量提供。请勿提交真实密钥或本地状态文件。默认使用 `deepseek-v4-flash`，交互式对话会调用真实接口并消耗额度。

```powershell
python main.py
```

首次启动时，连续按两次回车使用默认的 `user-a` 和 `window-1`。用 `/session ID` 切换会话，输入 `/quit` 或 `/exit` 退出。重启后输入相同的用户和会话 ID 即可接续对话。

## 运行示例

以下示例从两个空会话开始，省略了 `trace>` 日志，模型措辞可能不同。

```text
[window-1] you> 用 calculator 计算 17 × 19
agent> 323

[window-1] you> 用 calculator 把上次结果加 8
agent> 331

[window-1] you> 添加待办：准备周报
agent> 已添加待办：准备周报。

[window-1] you> /session window-2
[window-2] you> 列出我的待办
agent> 当前没有待办事项。

[window-2] you> /session window-1
[window-1] you> 列出我的待办
agent> 1. 准备周报
```

要验证模型确实调用了工具，可在第二次计算的日志中查找 `tool_success`，确认工具名为 `calculator`、结果为 `331`。要体验异步通知，可输入「使用 background_search 搜索 Agent，延迟 2 秒」。

## 系统设计

### Agent Loop 与工具注册

[工具注册表](src/tools.py) 为每个工具提供名称、描述和参数 Schema。计算器使用 AST 白名单解析四则运算；`search` 和 `background_search` 使用模拟数据，不联网搜索。`todo` 管理当前会话的待办，`task_control` 查询或取消后台任务。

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

## Context 与 Memory

### 上下文组装与压缩

每轮调用前，[Runtime](src/runtime.py) 先召回记忆并估算开销，再调用 [compress() 和 build_context()](src/context.py)。先压缩再组装，能让本轮请求直接使用刚生成的摘要。

```text
系统提示 → 用户记忆 → 会话摘要 → 早期工具记录 → 当前会话消息与工具结果
```

`AGENT_INPUT_BUDGET` 默认值为 8192，估算时计入工具 Schema。预算允许且消息不超过 20 条时，保留全部未压缩消息。触发压缩后，以最近约 10 条消息为目标，按用户轮次切分，避免拆散当前轮的工具调用和结果。当前轮与必要配置仍超出预算时，返回错误并提示缩短输入。

旧对话用模型提取目标、结论、未完成项和偏好，失败或摘要输入过长时改用文本摘录。工具单独处理，长结果保留关键字段和预览，历史保留最近 8 条工具记录。预算紧张时记忆、摘要、工具记录可能被截短或省略。压缩会丢失原文，待办仍可通过工具查询。

### Memory 召回与放置

- **写入**：输入通过预算检查后，只有以「记住」或「请记住」开头并带有内容的请求才写入长期记忆。例如「记住：我偏好 Java 示例」。
- **召回**：每轮模型调用前，[JsonStore.recall()](src/store.py) 从当前 `user_id` 的记忆中，按与本次输入的字符重叠程度排序，最多取 3 条。切换会话后仍可使用同一用户的偏好。
- **放置**：将召回内容作为独立的 `system` 消息放在系统提示之后、会话摘要之前，标明当前指令优先。预算不足时可截短或省略。

## 测试

### 离线测试

显式关闭真实接口测试，不消耗 API 额度：

```powershell
$env:RUN_DEEPSEEK_REGRESSION='0'
python -m unittest discover -s tests -v
```

离线测试包括 [20 条核心用例](tests/test_runtime.py)、[80 条矩阵用例](tests/test_regression_matrix.py) 和 [17 条专项用例](tests/test_v3.py)，共 117 条。专项用例覆盖多轮追问、预算、决策记录、异常参数、断流、队列恢复和异步通知等。默认发现 122 条测试，跳过 5 条付费测试。

### 真实 DeepSeek API 回归测试

会消耗少量 API 额度，仅在确认 `.env` 有有效 Key 后运行：

```powershell
$env:RUN_DEEPSEEK_REGRESSION='1'
python -m unittest discover -s tests -p test_deepseek_regression.py -v
```

这 5 条用例走真实流式接口，验证直接回答、计算器、实际新增待办、多轮计算追问，以及收到首个真实文本分片后主动中断消费并在同一会话重新提问。测试使用临时状态文件。测试结束后在 PowerShell 执行 `Remove-Item Env:RUN_DEEPSEEK_REGRESSION`，恢复默认离线模式。

## 设计取舍与局限性

| 设计 | 选择与限制 |
| --- | --- |
| 本地 JSON 存储 | 便于查看和复现；同一状态文件仅支持单进程，用户 ID 用于数据分组，不提供身份认证。 |
| 字符匹配召回 | 无需向量库，但可能漏掉同义表达。没有最低相关性阈值，零匹配的记忆也可能入选。 |
| 输入预算与摘要 | 启发式估算与实际 Token 数有偏差，摘要不能还原原文。精确待办清单应重新调用工具查询。 |
| 进程内线程池 | 无需外部任务服务；重启后可读取已保存的事件，但无法续跑未完成的任务。 |
| 写操作与重试 | 不自动重放中断请求，但无法防止用户手动重试造成重复写入。[第 4 题](ARCHITECTURE_DESIGN.md) 讨论了持久化幂等方案，当前代码未实现。 |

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
