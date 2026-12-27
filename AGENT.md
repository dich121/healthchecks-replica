# Healthchecks Agent · 工具调用层

在现有 Healthchecks 数据模型之上加入的一层 **LLM 工具调用 / MCP**：模型不直接写 SQL，而是通过 JSON Schema 工具读取检查项、上报心跳、创建或暂停检查项。

## 组成

```text
用户 / MCP client
        |
        +-- python -m healthagent.cli run ...
        |       -> AgentLoop -> OpenAI-compatible /chat/completions -> tool_calls
        |                                  |                          |
        |                                  +<---- tool result --------+
        |
        +-- python -m healthagent.mcp_server --project-id 1
                -> JSON-RPC 2.0 over stdio -> tools/list / tools/call
                                                        |
                                                        v
                                      ToolRegistry (6 tools, bound to one Project)
                                                        |
                                                        v
                                 Django ORM / Check.record_ping() / set_paused()
```

`healthagent/` 的职责：

- `tools.py`：6 个项目级工具 + JSON Schema 校验；所有查询都带 `project_id`，跨项目检查项返回 `not_found`。
- `loop.py`：OpenAI-compatible `tools` / `tool_calls` 协议的多步 Agent 循环；`ScriptedModel` 用于离线测试，`OpenAICompatibleModel` 使用标准库 `urllib`，无 LangChain / LangGraph 依赖。
- `mcp_server.py`：MCP 常用子集（`initialize`、`tools/list`、`tools/call`、`ping`），newline-delimited JSON-RPC 2.0 over stdio。
- `cli.py`：列项目、列工具、执行自然语言任务；`--trace` 输出 JSONL 事件。
- `tests/`：22 个 Agent 测试（工具、循环、模型客户端、MCP）。

## 工具

| 工具 | 写操作 | 作用 |
|---|---|---|
| `list_checks(state?)` | 否 | 列出当前项目检查项；可按 `waiting/up/down/paused` 过滤。 |
| `get_check(check_id)` | 否 | 单个检查项详情、最近 5 次状态变化、心跳次数。 |
| `create_check(name, period_minutes?, grace_minutes?)` | 是 | 创建固定周期检查项（默认 60 / 10 分钟）。 |
| `ping_check(check_id)` | 是 | 调用模型 `Check.record_ping()` 上报心跳。 |
| `pause_check(check_id)` | 是 | 调用 `Check.set_paused(True)`，幂等。 |
| `resume_check(check_id)` | 是 | 调用 `Check.set_paused(False)`，幂等。 |

写工具默认隐藏：CLI / MCP 都需要显式加 `--allow-write`。工具描述也会要求模型只在用户明确提出时才写。

## 快速开始（PowerShell）

```powershell
cd C:\path\to\healthchecks
python -m healthagent.cli projects
python -m healthagent.cli tools --project-id 1

$env:OPENAI_API_KEY = 'sk-...'
# 可选：兼容 OpenAI /chat/completions 的提供方
$env:OPENAI_BASE_URL = 'https://api.openai.com/v1'
$env:OPENAI_MODEL = 'gpt-4.1-mini'

# 默认只读；确认要写时再加 --allow-write
python -m healthagent.cli run --project-id 1 "看看现在有没有故障的检查项"
python -m healthagent.cli run --project-id 1 --allow-write "给 backup 上报一次心跳"
```

`--trace out.jsonl` 会把每一步的 assistant/tool 事件写成 JSON Lines（只含工具参数与结果，不含 API key）。

## 作为 MCP server 使用

```powershell
# 只读（默认）
python -m healthagent.mcp_server --project-id 1
# 允许写工具
python -m healthagent.mcp_server --project-id 1 --allow-write
```

MCP 客户端配置片段（把路径改成实际仓库路径）：

```json
{
  "mcpServers": {
    "healthchecks": {
      "command": "python",
      "args": ["-m", "healthagent.mcp_server", "--project-id", "1"],
      "cwd": "C:\\path\\to\\healthchecks"
    }
  }
}
```

已实现的 MCP 方法：`initialize`、`notifications/initialized`、`ping`、`tools/list`、`tools/call`。工具失败以 MCP `isError: true` 返回，让客户端/模型看到错误信息。

## 可靠性 / 安全设计

- **项目隔离**：注册表在构造时绑定一个 `Project`；`get_check` / `ping_check` 等使用 `pk + project_id` 查询，跨项目 id 返回 `not_found`。
- **默认只读**：不启动 `--allow-write` 时 `openai_tools()` / `mcp_tools()` 都不会出现写工具，`call()` 也会拒绝。
- **参数校验**：工具定义同时是 JSON Schema；校验类型、required、enum、minimum/maximum、maxLength，并拒绝多余字段。
- **模型犯错可恢复**：非法 JSON 参数、未知工具、校验失败都以 `{ok:false,error:{code,message}}` 返回给模型，不崩溃。
- **步数保护**：默认最多 8 步；到达上限返回 `finished=false`，避免无限工具调用。
- **复用业务不变量**：写工具调用现有的 `record_ping()` / `set_paused()`，不绕过事务、`select_for_update`、outbox 与 webhook 逻辑。
- **日志**：`--trace` 只在本地写用户指定的 JSONL 文件。

## 测试

```powershell
python manage.py test healthagent
python manage.py test
```

新增 22 个测试（全量 59 个）：

- 6 个工具的读写、校验、项目隔离、只读模式；
- Agent loop：工具调用、多个 tool_calls、非法 JSON 回喂、最大步数、无工具直接回答；
- `OpenAICompatibleModel` 请求头/请求体/响应解析（`unittest.mock` 替换 `urlopen`，不访问外网）；
- MCP：initialize、tools/list、tools/call、错误 isError、stdout 协议、NDJSON serve。

> 没有真实 LLM key 时可以用 `ScriptedModel` 离线演示完整 tool loop；现有测试没有对任何在线 LLM 发请求。

## 已知边界

- 这是本地 CLI / MCP 工具层，不是对外网开放的服务；没有网络认证和每轮人工确认（写能力由 `--allow-write` 明确开启）。
- MCP 只实现了工具调用所需的核心方法，不包含 resources、prompts、sampling。
- 目前没有向量记忆 / 多 Agent；先把工具 schema、循环和可测性做好。
