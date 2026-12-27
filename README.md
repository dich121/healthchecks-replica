# Healthchecks 复刻版 · 定时任务心跳监控与告警

> **个人复刻项目，非官方实现。** 产品概念参考 [healthchecks.io](https://healthchecks.io) 及其开源项目 [healthchecks/healthchecks](https://github.com/healthchecks/healthchecks)，本仓库是学习与作品集用途的 Django 实现。

一个基于 Django 的轻量级定时任务监控服务：脚本只要在成功结束时请求自己的心跳 URL，系统就能发现「该来却没来」的任务，并在故障与恢复时通过邮件或 Webhook 发出通知。

功能更完整的使用和部署说明见 [DEPLOY.md](DEPLOY.md)。

## 功能一览

- **HTTP 心跳**：每个检查项生成独立 UUID 地址，支持 GET / POST，无浏览器会话即可上报。
- **两种调度**：固定周期（分钟）或 5 段 Cron 表达式（按北京时间计算），可设宽限期。
- **状态与时间线**：等待首次心跳 → 正常 → 故障 → 恢复；支持暂停 / 恢复监控，记录每次心跳和状态变化。
- **可用率**：按实际监控时长计算近 7 / 30 天可用率，自动排除暂停时段。
- **通知渠道**：邮件；Webhook（项目级或单个检查项级，可停用）。
- **通知可靠性**：失败重试 + 退避、手动重排失败通知、每渠道顺序约束、状态机持久化。
- **Webhook 签名**：可选的 HMAC-SHA256 签名，防止接收端处理伪造请求。
- **运维入口**：`/healthz/` 反映 worker 是否存活；Django admin 可查看检查项、心跳、状态变化和通知。
- **Agent 工具调用层**：`healthagent/` 提供 6 个项目级工具、MCP stdio server、OpenAI-compatible function-calling loop；默认只读。详见 [AGENT.md](AGENT.md)。

## Agent 工具调用层（新增）

在现有数据模型上增加了一个面向 LLM 的工具层，而不是重做一套存储：

- `healthagent/tools.py`：`list_checks`、`get_check`、`create_check`、`ping_check`、`pause_check`、`resume_check`，带 JSON Schema 校验、项目隔离与默认只读；
- `healthagent/loop.py`：OpenAI-compatible `tools` / `tool_calls` 多步循环，非法参数回喂给模型，max steps 防护；
- `healthagent/mcp_server.py`：stdin/stdout JSON-RPC 2.0 的 MCP server（`initialize` / `tools/list` / `tools/call` / `ping`）；
- `healthagent/cli.py`：`python -m healthagent.cli projects`、`tools --project-id 1`、`run --project-id 1 "..."`。

用法、MCP 配置和安全边界见 [AGENT.md](AGENT.md)。

## 架构

```mermaid
flowchart LR
  S[脚本 / Cron] -->|GET / POST /ping/{uuid}| W[Django Web]
  W -->|record_ping| C[(Check / Ping)]
  K[sendalerts worker<br/>每 5 秒] --> C
  C -->|next_scan 到期| T[超时检测]
  T -->|Flip + Notification<br/>同一事务| O[(Notification outbox)]
  O --> D[dispatcher]
  D --> E[Email]
  D --> H[Webhook + HMAC]
```

关键路径：

1. **心跳**：`Check.record_ping()` 在事务内锁定检查项，必要时补记超时 / 恢复状态，再更新 `last_ping` 与下一次扫描时间。
2. **扫描**：`sendalerts` 每 5 秒用带索引的 `next_scan` 分批查找到期任务，最多每批 500 条，避免全表扫描。
3. **状态变化与 outbox**：`Flip` 和对应的 `Notification` 在同一事务内写入；`(flip, channel)` 联合唯一约束防止重复入队。
4. **投递**：dispatcher 以数据库条件更新抢占待发通知；同一渠道中，前一条尚未到终态时，后一条不会越过它。

## 可靠性设计

### 超时与并发

- 超时判定只在 `now >= alert_after` 时发生；`alert_after` 由最近心跳、固定周期 / Cron、宽限期和暂停 / 恢复时间推导。
- `mark_timeout()` 更新前会再次比对最近心跳、周期、Cron、宽限期、暂停与恢复时间；旧扫描结果不会覆盖新心跳或新配置。
- MySQL 上使用 `select_for_update()` 锁定任务行；SQLite 下该语句不生效，只适合单机逻辑验证。
- 暂停 / 恢复是幂等的，重复请求不会产生重复的 Flip 或通知。

### 通知投递

- 状态：`queued` → `sending` → `sent` / `failed` / `cancelled` / `preview`；等待重试时为 `retrying`。
- 初始尝试 + 2 次重试，共最多 3 次尝试：第 1 次失败后等 60 秒，第 2 次失败后等 300 秒。每次尝试记录在 `attempts`。
- 可重试：HTTP 408 / 425 / 429 / 5xx、网络异常 / 超时、SMTP 服务异常。
- 不重试：其他 HTTP 4xx、配置或验证失败、SMTP 认证失败、收件人被拒、未知异常。
- 重试期间仍遵守同渠道顺序：例如超时通知还在 `retrying` 时，后续恢复通知会保持 `queued`，不会先发。
- 重试可能造成重复投递；Webhook 请求体里的 `notification_id` 在多次尝试间保持不变，接收端可用它做幂等去重。
- 管理员可在 Django admin 的「通知记录」中勾选 `failed` 记录，执行「重新发送所选失败通知」重新排队。

### Webhook 签名

给 Webhook 渠道配置 `signing_secret` 后，每个请求会带：

```
X-Healthchecks-Signature: sha256=<hex-digest>
```

摘要为 `HMAC-SHA256(secret, 原始请求体字节)`。接收端应使用原始 body 验证，例如：

```python
import hashlib
import hmac

expected = "sha256=" + hmac.new(secret.encode(), raw_body, hashlib.sha256).hexdigest()
ok = hmac.compare_digest(expected, request.headers["X-Healthchecks-Signature"])
```

Webhook 请求体包含 `notification_id`、`event`（`timeout` / `recovery` 等）、`occurred_at`、`project`、`check`、`check_id`、`message`。

## 快速开始

要求 Python 3.12。Windows 推荐直接双击 `Healthchecks.cmd` 或运行 `python start.py`，启动器会同时拉起 Waitress Web 和监控线程。

```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
python manage.py migrate
python manage.py createsuperuser
python manage.py runserver       # 终端 1：Web 面板
python manage.py sendalerts      # 终端 2：扫描与发送通知
```

仅跑一轮扫描和投递可使用 `python manage.py sendalerts --once`。

默认使用项目目录下的 SQLite（`db.sqlite3`）。配置 `HC_MYSQL_*` 环境变量可切换到 MySQL 8.4；Docker Compose、SMTP、HTTPS、SQLite → MySQL 迁移等完整部署方式见 [DEPLOY.md](DEPLOY.md)。

## 测试

```powershell
python manage.py test
```

当前 **59** 个测试（原有 37 个 + 新增 22 个 Agent 测试），使用 Django `TestCase` / `SimpleTestCase` 与 mock，不依赖外部网络或数据库服务。覆盖：

- 超时边界：截止前 1 秒 / 恰好到期、重复扫描幂等、旧扫描与并发心跳的竞态；
- 固定周期与 Cron 的时区、非法表达式、日期边界；
- 暂停 / 恢复幂等、跨项目访问隔离、分页与筛选、可用率窗口；
- 通知去重、渠道独立、投递顺序、渠道变更取消、in-flight 超时；
- **重试**：5xx 等待后成功、4xx 不重试、重试上限、退避间隔、超时异常、未知异常不泄漏详情；
- **签名**：HMAC 覆盖原始请求体、渠道签名密钥传递、仅 Webhook 允许配置签名密钥；
- 管理后台手动重排失败通知；
- **Agent 工具层**：6 个工具的读写与项目隔离、只读模式、JSON Schema 校验、tool-calling 多步循环、非法 JSON 回喂、最大步数、MCP initialize / tools/call 与 NDJSON stdio。

## 目录

```text
checks/                 Django 应用：模型、视图、dashboard、通知与测试
  management/commands/   sendalerts（扫描 / 投递）、import_sqlite（SQLite → MySQL）
monitor/                Django 项目设置与 URL 入口
healthagent/            Agent 工具层：tools / loop / MCP server / CLI / tests
AGENT.md                Agent 层的使用、MCP 配置与安全边界
DEPLOY.md               本机启动、MySQL 迁移、Docker Compose 部署
```

## 已知边界

- 这是**心跳式**监控（由任务主动上报），不主动探测 URL；
- MySQL 的 `select_for_update` 并发语义需要 MySQL 实例验证，SQLite 测试只覆盖业务逻辑；
- 单 worker 为默认部署形态；多 worker 的抢占与顺序依赖数据库条件更新。
