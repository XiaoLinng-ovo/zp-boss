# BOSS 招聘独立 FastAPI 服务设计

> 版本：v1.1
>
> 日期：2026-12-14
>
> 实现状态：Windows 原生独立工作台、按账号复用 profile、本机 FastAPI 和本地 SQLite 发布防重已实现。不接入主系统；以下涉及跨系统会话、多租户权限和接入流程的内容保留为历史设计草案，不能作为已实现的 HTTP 契约。当前路由和启动命令以 [独立服务 README](../apps/boss-service/README.md#独立本机-fastapi) 为准。
>
> 在线验收边界：用空白测试 profile 直接访问招聘入口已收到 HTTP 200，最终停留在 BOSS 域名下的页面，登录核验正确返回未登录。真实账号扫码或短信、关闭重开后的会话有效性、真实职位提交和生产出口控制仍待单独验收。

## 1. 目标

先提取 Docker 执行链路中的 BOSS 能力，再在 Windows 上独立完善和验收，最后通过 FastAPI 接入招聘平台。接口章节是讨论稿，在独立功能验收后才冻结；提取和完善阶段不修改主系统调用链：

- 不使用 Docker 或虚拟机；
- BOSS 浏览器、登录态、职位填报和平台核对由独立服务负责；
- 招聘平台只负责业务权限、企业/用户归属、岗位草稿、发布审批和审计；
- 两个项目不共享数据库表、不直接导入对方业务模块；
- 以后其他招聘框架只要实现 HTTP 客户端即可使用 BOSS 能力；
- 默认只允许 BOSS 登录、登录态保存恢复、职位发布和发布结果核对；消息、简历抓取、自动沟通、定时发布不在本版本开放。

本设计是对当前仓库已有 BOSS 登录和职位发布能力的服务化封装，不代表实现 BOSS 官方 API，也不代表覆盖 BOSS 网站的全部功能。

### 1.1 提取边界

源头以 `apps/channel-desktop-agent/desktop_agent/` 及其 `tests/`、`fixtures/` 为准，从源代码提取，不复制容器镜像、数据卷或生产账号资料。

| 现有代码 | 处理方式 | 验证重点 |
| --- | --- | --- |
| `publication.py`、`publication_details.py` | 提取字段校验、表单回读、确认摘要和单次提交规则；让浏览器适配层执行页面操作 | 社招、校招、实习、兼职四类岗位；字段不符不出确认摘要 |
| `profile.py`、`protocol.py`、`session.py` | 提取归档校验、会话生命周期和输入约束；旧 IPC 格式不作为新 HTTP 契约 | 登录态导入导出、会话失效、跨连接拒绝 |
| `playwright_form.py` | 复用可移植的 DOM 定位与表单读写，在 Windows 上重新验证 | 唯一控件、字段回读、最终提交不在填表流程发生 |
| `sms_login.py`、`publication_inspection.py` | 保留短信登录和只读核对行为，替换依赖 `accessibility.py` 的 Linux 交互；扫码截图及身份识别也重新验证 | Windows 真实扫码、短信和只读核对；同名职位不判定成功 |
| `linux_backend.py`、`playwright_browser.py` 的进程管理、Docker 入口、Node broker | 不迁移 Linux/X11、GLib、`/proc` 和容器编排，用独立 Windows runner 替换 | 关闭、崩溃、重启时正确回收独占浏览器进程 |
| `ChannelLoginService`、`ChannelPublicationExecutionService` | 保留在招聘平台 | 连接归属、归档加密、审批、审计与任务状态不随执行器迁移 |

## 2. 总体架构

```text
招聘平台 Web/API
    |
    | 版本化 HTTPS/loopback HTTP + Bearer Token
    v
BOSS FastAPI Service（独立目录/独立进程）
    |
    +-- Session Manager       会话租约、并发、超时、恢复
    +-- Profile Adapter        账号 profile 生命周期和显式备份
    +-- Browser Runner         每账号独立 Windows Chromium persistent context
    +-- Login Workflow         QR/短信登录、人工核验、身份确认
    +-- Publication Workflow   prepare/confirm/inspect
    +-- SQLite                 服务自己的运行记录，不连接招聘平台数据库
    |
    v
Windows Chromium / Chrome
    |
    v
BOSS 网站（只允许经过域名和请求策略校验的 HTTPS）
```

### 2.1 主项目职责

主项目继续负责：

1. 用户登录、企业权限、CSRF、租户隔离；
2. BOSS 连接记录及连接 revision；
3. 岗位草稿、岗位权限和发布审批；
4. 发布任务的业务审计、CAS 状态和页面展示；
5. 调用 BOSS 服务并把服务状态映射给 Web 前端；
6. 不把租户权限判断下放给 BOSS 服务。

### 2.2 BOSS 服务职责

BOSS 服务只负责执行能力：

1. 启动和关闭 BOSS 浏览器会话；
2. 提供截图和受限人工操作；
3. 处理扫码登录、短信登录和登录结果核验；
4. 管理每个账号的固定 BOSS 浏览器 profile；本地可显式生成加密备份，但当前不提供导入；
5. 根据结构化岗位内容执行 `prepare`；
6. 只在显式确认后执行一次提交；
7. 只读核对平台岗位结果；
8. 记录执行器自己的会话、提交意图和结果，不连接招聘平台 PostgreSQL。

服务不接受任意 URL、JavaScript、Shell、CDP 端口、WebDriver 地址或任意平台命令。

## 3. 为什么使用 FastAPI

FastAPI 只作为跨项目控制面，不承载浏览器业务逻辑本身：

- Python 侧可复用现有校验、归档和可移植的页面逻辑；依赖 Linux 的部分按第 1.1 节替换；
- Windows 原生 Playwright 和 Chromium 进程管理放在同一个服务进程体系内；
- 招聘平台只依赖 OpenAPI/JSON 契约，不依赖 Python 包或 Node 模块；
- 后续可以将 FastAPI 服务独立部署、单独升级和单独验收。

FastAPI 服务不应直接把当前 Node `desktop-broker` 的内部 RPC 暴露给业务前端。内部浏览器协议继续作为服务内部实现，外部只暴露下面定义的领域接口。

## 4. 建议目录结构

首版可放在同仓库的 `apps/boss-service/`，但独立安装、运行和测试，不导入主系统代码。下列是最终形态；第一步只建立领域模块和独立测试，不创建 FastAPI 路由或主系统客户端。

```text
apps/boss-service/
  app/
    main.py                  # FastAPI app 和生命周期
    config.py                # 环境变量、路径、端口、密钥
    auth.py                  # Bearer token / 可选 mTLS
    schemas.py               # Pydantic 请求/响应模型
    errors.py                # 稳定错误码
    api/
      health.py
      sessions.py
      publications.py
    domain/
      session_manager.py
      login_workflow.py
      publication_workflow.py
      profile_adapter.py
    browser/
      windows_runner.py      # Windows Playwright runner
      process_tree.py         # Job Object / 进程回收
      network_policy.py
    store/
      sqlite.py
      migrations/
  tests/
    test_api_contract.py
    test_session_state.py
    test_publication_state.py
    test_profile_adapter.py
    test_windows_runner.py
  pyproject.toml
  README.md
```

BOSS 服务只依赖公开的 JSON 契约。主项目可以放一个很薄的客户端适配器，例如 `BossServiceClient`，不复制 BOSS 浏览器实现。

## 5. HTTP 基础约定

### 5.1 地址和版本

默认只监听：

```text
http://127.0.0.1:4020
```

生产或跨机器调用必须使用 HTTPS，推荐额外使用 mTLS。所有业务接口前缀为：

```text
/v1
```

服务启动后提供：

```text
GET /health
GET /ready
GET /openapi.json
```

### 5.2 认证头

```http
Authorization: Bearer <BOSS_SERVICE_TOKEN>
X-Request-Id: <caller-generated-uuid>
Idempotency-Key: <uuid-for-mutating-request>
Content-Type: application/json
```

要求：

- Token 至少 32 字符，服务启动时校验；服务端由凭证解析稳定的调用方 ID，轮换 Token 不改变该 ID；
- Token 不写入日志、异常、截图或 SQLite；
- 默认拒绝非 loopback 来源；
- 生产跨机器部署使用 HTTPS/mTLS 和来源 IP allowlist；
- 所有写操作必须支持 `Idempotency-Key`，但浏览器点击本身绝不自动重试。

### 5.3 统一错误格式

```json
{
  "error": {
    "code": "SESSION_NOT_FOUND",
    "message": "BOSS 会话不存在或已过期",
    "retryable": false,
    "request_id": "2ed2f4a4-6ca8-4bf0-a7ae-5f7b3c02de3d"
  }
}
```

服务对外只返回稳定错误码，不返回异常栈、文件路径、Cookie、Token、手机号或平台页面原始 HTML。

## 6. 核心数据模型

### 6.1 调用方绑定

```json
{
  "organization_id": "00000000-0000-4000-8000-000000000028",
  "owner_user_id": "084f5185-1078-4129-aa34-a8532c3751dc",
  "connection_ref": "platform-connection-123",
  "provider": "boss",
  "generation": 7
}
```

`organization_id` 和 `owner_user_id` 不能替代主项目授权。BOSS 服务将绑定与认证调用方 ID 固化到会话和任务。后续资源请求由适配器传递业务系统已授权的绑定，服务逐项校验；其他调用方不可访问资源，同一调用方传入不匹配的绑定时返回 `SESSION_SCOPE_MISMATCH`。正式 OpenAPI 将定义绑定头及其格式。

### 6.2 Session

```json
{
  "session_id": "8ccf2d9c-3fa4-4efb-b4c1-b3e7a0c1d93b",
  "connection_ref": "platform-connection-123",
  "provider": "boss",
  "purpose": "login",
  "state": "waiting_login",
  "expires_at": "2026-12-14T08:30:00Z",
  "sequence": 3,
  "capabilities": {
    "guided_login": true,
    "sms_login": true,
    "publication": false,
    "inspection": false
  }
}
```

会话默认 10 分钟。服务最多同时运行 `BOSS_SESSION_CAPACITY` 个浏览器会话，默认 2，范围 1 到 8。

### 6.3 Profile

独立验收使用 [Windows 本地入口](../apps/boss-service/README.md#windows-本地验收)。运行时以账号别名定位固定 profile：`%LOCALAPPDATA%\SmartRecruit-Boss\accounts\<alias>\browser-profile`，账号锁和异常恢复标记均位于同一账号目录。正常重启直接复用该 profile；不会自动导入旧归档或把多个账号合并。`backup-and-exit` 仅在浏览器正常关闭后、释放账号锁前生成按当前 Windows 用户 DPAPI 加密的备份文件。只有显式备份受此加密保护，不代表整个 profile 目录已加密。归档限制沿用现有实现：压缩后不超过 4 MiB、解压后不超过 32 MiB、最多 4096 个文件，只允许白名单路径。

阶段 3 拟由服务端将认证调用方、组织、所有者和连接映射到不可由调用方指定的 profile 标识，校验连接 revision，不暴露本地别名或路径。同一账号的操作串行，不因更换 session 而换 profile；关闭操作会话和关闭账号浏览器是不同的生命周期。服务端不得把 profile 内容写入日志或 SQLite。

### 6.4 本机账号管理实现与 HTTP 接口草案

2026-12-14 已增加 `AccountStore` 和 `accounts` CLI。账号索引位于独立服务的本机 SQLite，浏览器凭证由每账号独立 profile 持久保存。账号启停与浏览器启动共用跨进程账号锁。`last_ok_at` 记录历史招聘端核验成功，当前页面登录状态由实时核验确定。列表可登记已有 profile，其初始核验记录为空。

借鉴的本地源码为 `boss-recruiter-reference/backend/web/routes/boss_accounts.py` 的每账号 profile、重新登录及招聘端入口，以及 `gemini-web2api-go-reference/internal/app/cookie_pool.go` 的账号元数据和结果记录。招聘端参考使用 DrissionPage 与系统 Chrome，本机现有执行器继续使用 Playwright persistent context。浏览器驱动差异与真实页面退空白的关系仍待在线验证。

以下接口为后续 FastAPI 草案。主框架通过服务端账号 ID 选择账号，授权调用方、组织和所有者校验仍遵循 6.1。

| 接口 | 请求与结果 |
| --- | --- |
| `POST /v1/accounts` | 接收 `label`，生成服务端 `accountId` 及固定 profile 映射，返回账号元数据。 |
| `GET /v1/accounts` | 列出授权范围内账号，返回启停状态、运行状态与历史核验时间。 |
| `GET /v1/accounts/{accountId}` | 返回账号详情，包含最近使用时间、规范错误码及失败次数。 |
| `PATCH /v1/accounts/{accountId}` | 接收可选 `label`、`status`，启停变更与账号 worker 互斥，忙时返回冲突。 |
| `POST /v1/accounts/{accountId}/login` | 使用固定 profile 创建登录会话，返回 `sessionId` 和登录阶段。 |
| `POST /v1/accounts/{accountId}/verify` | 调度该账号 worker 实时核验招聘端角色，更新历史结果，返回本次核验状态。 |

本机 CLI 中的 `key` 为当前手动选择的环境别名。HTTP 层接入时由账号 ID 定位服务端映射，调用方通过账号授权访问相应环境。求职者登录可由 profile 保存，其招聘者角色能力由招聘端页面核验结果决定。平台账号唯一身份与组织绑定验收继续按阶段 3 实施。

## 7. 接口设计

以下为阶段 3 的接口草案，均未实现。示例省略认证头，但实际调用必须带认证头。

### 7.1 健康检查

#### `GET /health`

只表示进程存活，不检查 Chromium。

响应：

```json
{
  "service": "boss-service",
  "protocol": 1,
  "version": "1.0.0",
  "status": "ok"
}
```

#### `GET /ready`

检查 SQLite、账号存储目录、Playwright 浏览器依赖和 Windows runner 是否可用。

```json
{
  "status": "ready",
  "browser": "chromium",
  "publication_protocol": 1,
  "capacity": 2,
  "active_sessions": 0
}
```

### 7.2 创建登录会话

#### `POST /v1/sessions`

用途：为指定用途启动 BOSS 浏览器。不会自动声称已登录，也不会执行发布。

请求：

```json
{
  "binding": {
    "organization_id": "00000000-0000-4000-8000-000000000028",
    "owner_user_id": "084f5185-1078-4129-aa34-a8532c3751dc",
    "connection_ref": "platform-connection-123",
    "provider": "boss",
    "generation": 7
  },
  "purpose": "login",
  "requested_session_id": "8ccf2d9c-3fa4-4efb-b4c1-b3e7a0c1d93b"
}
```

`purpose` 固定为 `login`、`publication` 或 `inspection`，创建后不可修改。服务端按绑定打开或复用固定 profile；新连接只能先做登录，非登录用途必须重新核验当前平台会话并完成相应的账号归属校验。账号被占用时返回冲突，不抢占、不另开同一 profile。调用方不得指定 profile 文件、浏览器路径、启动参数、URL 或代理。

响应：`201 Created`，返回 Session 对象和第一帧为空的状态。

### 7.3 读取会话状态

#### `GET /v1/sessions/{session_id}`

响应：

```json
{
  "session_id": "8ccf2d9c-3fa4-4efb-b4c1-b3e7a0c1d93b",
  "state": "waiting_login",
  "sequence": 4,
  "expires_at": "2026-12-14T08:30:00Z",
  "frame": null,
  "login_feedback": null,
  "sms_feedback": null
}
```

### 7.4 获取浏览器画面

#### `POST /v1/sessions/{session_id}/view`

请求体为空。仅登录用途且页面仍在受限登录流程时允许取图。响应包含 1280x800 JPEG data URL：

```json
{
  "session_id": "8ccf2d9c-3fa4-4efb-b4c1-b3e7a0c1d93b",
  "state": "waiting_login",
  "sequence": 5,
  "frame_id": "b5dcf4a4-76b4-4bf3-9362-3dc3b5e8bfc1",
  "frame": {
    "width": 1280,
    "height": 800,
    "image": "data:image/jpeg;base64,..."
  }
}
```

`frame_id` 和 `sequence` 只对下一次操作有效，默认 5 秒过期。服务必须在收到操作前校验 frame 绑定，不能接受没有新截图的点击。

### 7.5 登录和人工操作

#### `POST /v1/sessions/{session_id}/actions`

请求：

```json
{
  "sequence": 5,
  "frame_id": "b5dcf4a4-76b4-4bf3-9362-3dc3b5e8bfc1",
  "action": {
    "kind": "login_mode",
    "mode": "qr"
  }
}
```

允许的 `action.kind`：

- `login_mode`: `qr` 或 `sms`；
- `verify_login`: 重新核验登录状态；
- `sms_request`: 手机号和明确同意协议；
- `sms_login`: 六位验证码；
- `click`: 1280x800 范围内的坐标；
- `drag`: 2 到 80 个坐标点；
- `pointer`: `down/move/up/cancel`；
- `text`: 仅允许明确支持的文本输入；
- `key`: `Tab/Enter/Backspace/Escape`；
- `refresh`: 刷新 BOSS 登录页；
- `confirm_identity`: 用户确认 recruiter 和 company；保存统一走 `/save`。

输入结果只返回状态，不返回 DOM、Cookie 或平台页面源代码。

仅登录用途会话允许这些动作，通用输入还必须验证当前页面及目标属于受限登录或验证区域，否则拒绝。发布及核对会话不能接收通用输入；遇到额外验证则暂停，在独立登录会话完成后再继续。覆盖用坐标或 Enter 绕过 `confirm` 的拒绝测试。

### 7.6 保存登录态

#### `POST /v1/sessions/{session_id}/save`

前置条件：

1. BOSS 服务已经通过独立的登录核验；
2. 调用方已提交 `confirm_identity`；
3. session 仍在有效期内；
4. 浏览器正常关闭并确认进程树已退出。

响应：

```json
{
  "state": "saved",
  "identity": {
    "recruiter_name": "招聘者",
    "company_name": "平台公司",
    "confirmed_at": "2026-12-14T08:25:00Z"
  },
  "login_verified": true
}
```

该草案中的 `/save` 表示确认浏览器正常关闭并保留本机固定 profile，不返回 Cookie 或归档。主系统按原 revision 条件更新连接状态；重开后仍须核验平台登录，`saved` 不表示远端会话一直有效。关闭不确定时返回 `RECOVERY_REQUIRED`，不对外报告已保存、不释放容量。未来若需要跨服务备份，另行设计经授权的备份接口，不混入日常会话创建或保存。

### 7.7 关闭会话

#### `POST /v1/sessions/{session_id}/close`

请求体为空，只关闭，不保存；关闭结果不确定时必须返回 `recovery_required`。服务不提供未经认证的强制删除会话接口。

### 7.8 准备职位发布

#### `POST /v1/sessions/{session_id}/publications/prepare`

仅接受 `publication` 会话。`publication_id` 来自主系统稳定的执行任务 ID，独立验收时则由本地工具生成并持久化。首版任务不得跨连接重绑。

请求：

```json
{
  "publication_id": "platform-execution-456",
  "content": {
    "title": "高级后端工程师",
    "description": "负责核心业务服务的设计、开发与持续优化。",
    "location": "上海市浦东新区某路 100 号",
    "salary_min": 20000,
    "salary_max": 35000,
    "salary_months": 13,
    "education": "bachelor",
    "experience": "3_5",
    "employment_type": "full_time",
    "recruitment_type": "social_full_time",
    "phone_exchange_assistant": "disabled",
    "details": null
  }
}
```

服务执行：

1. 只访问 BOSS 可信页面；
2. 打开发布表单；
3. 填写结构化字段；
4. 回读实际字段、账号、公司、地址和辅助选项；
5. 检测字段不支持、控件歧义、权限不足和平台验证；
6. **绝不点击最终发布按钮**。

响应：

```json
{
  "publication_id": "platform-execution-456",
  "state": "awaiting_confirmation",
  "confirmation_digest": "d7eb07bc91d79d446a1762ade6748525b1fa9dddde6ac53ae3abe880160273b2",
  "expires_at": "2026-12-14T08:27:00Z",
  "snapshot": {
    "identity": { "recruiter": "招聘者", "company": "平台公司" },
    "fields": { "职位名称": "高级后端工程师", "学历": "本科" },
    "assistant": "disabled",
    "warnings": []
  }
}
```

如果实际页面和请求不一致，返回 `needs_attention`，不得生成可提交 digest。

### 7.9 确认职位发布

#### `POST /v1/sessions/{session_id}/publications/{publication_id}/confirm`

请求：

```json
{
  "confirmation_digest": "d7eb07bc91d79d446a1762ade6748525b1fa9dddde6ac53ae3abe880160273b2",
  "confirm": true
}
```

规则：

- digest 默认 120 秒有效；
- 按认证调用方和 `publication_id` 持久化唯一执行记录，并绑定连接和准备会话；换 session 或幂等键不能创建第二次提交；
- 原子落盘 `submitting` 和摘要消费记录后才允许点击；重启后未完成的提交归为 `unknown`，不能重放动作；
- 确认前必须重新检查 session、账号、公司、字段和 BOSS 来源；
- 只有 `confirm=true` 才允许点击最终按钮；
- 点击或响应异常后不得自动重试；
- 结果不明返回 `unknown`，提示人工到 BOSS 页面核对。

响应状态：`submitted`、`pending_review`、`published`、`needs_attention`、`unknown`。

### 7.10 平台职位核对

#### `POST /v1/sessions/{session_id}/publications/inspect`

仅接受 `inspection` 会话，且会话与任务的调用方、企业、账号连接必须匹配；不要求使用原发布会话。

请求：

```json
{
  "publication_id": "platform-execution-456",
  "title": "高级后端工程师"
}
```

只读访问 BOSS 的职位管理列表，不打开编辑表单，不执行发布。响应只能是：

- `not_found`：本次查询没有找到岗位，不等价于发布失败；
- `candidates_found`：找到同名候选岗位，不能自动认领为本次发布；
- `login_required`：登录态已失效；
- `unavailable`：平台核对未完成。

服务不得通过岗位名称单独推断外部岗位 ID 或发布成功。

#### `GET /v1/publications/{publication_id}`

按认证调用方查询已绑定任务的持久状态，与原会话是否存在无关。确认请求超时后只查询，不重发；如果结果为 `unknown`，继续用原任务做只读核对或人工核对，不换任务 ID、会话或幂等键重发同一操作。核对可以新建用途为 `inspection` 的会话。

## 8. 状态机

### 8.1 登录会话

```text
starting
  -> waiting_login
  -> verification_pending
  -> ready
  -> saving
  -> saved
  -> closed

任何运行阶段
  -> expired
  -> recovery_required
```

`ready` 只表示服务识别到 BOSS 招聘端的特征页面，并不等于平台账号身份已被业务系统自动证明。最终保存还需要用户确认 recruiter/company。

### 8.2 发布任务

```text
created
  -> preparing
  -> awaiting_confirmation
  -> submitting
  -> submitted / pending_review / published
  -> unknown
  -> needs_attention
```

`unknown` 不允许直接重试。平台必须先调用 `inspect` 或由用户到 BOSS 页面核对。

## 9. Windows 本机实现要求

### 9.1 浏览器

- 使用 Windows Playwright 管理独立 persistent context；
- 每个账号使用独立 persistent profile，不能使用用户默认 Chrome profile；同一账号通过文件锁只允许一个 runner；
- 默认使用 Playwright 固定版本 Chromium；系统 Chrome 仅作为经过验收的备选；
- 固定窗口尺寸 1280x800，统一输出 JPEG；
- 关闭 CDP、远程调试端口、VNC 和公共浏览器控制端口；
- 禁止调用方传入任意启动参数或网址。

### 9.2 进程和资源回收

- 生产服务要求使用 Windows Job Object 管理 Chromium 进程树；当前本地工作台使用进程检查与账号锁，不等同于 Job Object；
- Job Object 设置 `kill-on-job-close`，服务退出时回收子进程；
- 每个账号使用独立 profile；正常关闭后保留 profile 供该账号下次启动，异常关闭时保留现场并要求显式恢复；
- profile 目录 ACL 只允许服务账户访问；
- 关闭流程必须先发送正常关闭，再确认整个进程树退出；
- 未确认退出时状态为 `recovery_required`，不删除 profile，不复用容量。

### 9.3 网络策略

Playwright 请求拦截只作为附加防护。Windows 执行账户的浏览器子进程必须通过受控出口，禁止直连绕过；出口校验域名、DNS 解析目标、重定向及 WebSocket，阻断本机、内网、链路本地和云元数据地址。验收覆盖代理绕过和 service worker 发出的请求。以下是待实测收敛的域名清单：

- `www.zhipin.com` / `zhipin.com`；
- `zpstatic.com`；
- `img.bosszhipin.com`；
- 实际验收过程中由网络日志补充必要域名，不能直接放开所有互联网。

WebSocket 也要做域名白名单。服务端不允许用户通过请求参数关闭网络策略。

### 9.4 服务运行方式

以下是阶段 3 引入 FastAPI 后的本地启动示意，不是当前仓库可直接执行的命令。阶段 1、2 仅运行独立包与本地验收入口：

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e .
.\.venv\Scripts\playwright.exe install chromium
.\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 4020
```

主项目的一键启动只负责确认 `/ready`，不负责启动 BOSS 服务内部浏览器会话。BOSS 服务启动失败时，主项目仍可正常使用非 BOSS 功能。

## 10. 主项目接入方式

主项目新增一个很薄的 HTTP 客户端适配器：

```text
apps/api/src/integrations/boss-service/
  client.ts
  mapper.ts
  health.ts
```

适配器负责：

1. 将现有 `ChannelConnectionScope` 映射为 BOSS `binding`；
2. 将现有 `ChannelLoginAction` 映射为 FastAPI action；
3. 将 FastAPI 响应映射为当前前端使用的 `ChannelLoginView`；
4. 将当前 `ChannelPublicationContent` 转成 BOSS publication content；
5. 管理 timeout、request id、错误码映射和服务不可用提示；
6. 不在适配器中实现浏览器操作、DOM 定位或发布重试。

保留 `ChannelLoginService` 和 `ChannelPublicationExecutionService` 的业务职责。接入不只是原样替换 `LoginChild`：适配器需显式传递会话用途和 publication ID，把现有 `stop(capture=true)` 映射为 `/save`，确认超时后按任务查询，并测试现有 DTO 到 HTTP schema 的逐字段映射。现有前端路由、权限、岗位草稿和业务审计继续沿用。

推荐环境变量：

```env
BOSS_SERVICE_ENABLED=false
BOSS_SERVICE_URL=http://127.0.0.1:4020
BOSS_SERVICE_TOKEN_FILE=logs/runtime/channel-secrets/boss-service-token
BOSS_SERVICE_TIMEOUT_MS=65000
```

旧执行器退役后，才移除仅供旧 BOSS 执行链路使用的 Docker 配置；共享配置不误删。

## 11. 数据存储边界

### BOSS 服务 SQLite

建议表：

- `service_meta`：协议和版本；
- `boss_sessions`：session、binding hash、状态、租约和 runner pid/job id；
- `boss_publications`：调用方 + publication_id 唯一键、连接绑定、digest、提交意图、状态和结果摘要；
- `audit_events`：不含凭据的安全事件。

SQLite 只记录服务自己的执行状态。主项目仍在自己的 PostgreSQL 记录连接、岗位、审批和审计。两个数据库之间不做外键、不做跨库事务。

### 加密

- 独立工作台只在显式请求时使用当前 Windows 用户 DPAPI 生成备份；生产账号目录 ACL 和备份策略须单独验收；
- SQLite 不保存 Bearer Token 明文；
- 日志只保存会话/任务标识、状态和错误码，不保存 profile 内容、手机号、验证码和页面文本。

## 12. 迁移步骤

### 阶段 1：从 Docker 执行链路提取

按第 1.1 节保留可移植的领域规则和 fixture，浏览器交互通过窄接口替换。在独立目录交付 Python 包和可单独运行的回归测试；不引入 Docker、X11、Node broker、FastAPI 或主系统数据库依赖。退出条件是核心测试不启动容器和招聘系统即可运行，原 Docker 执行器不变。

交付位置：[独立 BOSS 核心包及功能审查](../apps/boss-service/README.md)。离线测试包含可选的新旧 mock 差分；浏览器和进程边界以 `ports.py` 表达，不提供实际 Windows 实现。内部 `DesktopSession.handle()` 不作为下文 HTTP `/v1` 契约，也不提供跨会话持久防重。

### 阶段 2：完善和独立验收 Windows 能力

先验收固定账号 profile、受限人工登录、登录区截图、职位预填及只读核对；分别验证正常重启、异常恢复和进程回收。当前本地入口不提供真实发布。真实发布验收须另行授权，并先完成持久防重和受控出口等生产前置项。退出条件是不开 Docker、不启动招聘系统，完成第 13 节的对应真实验收。

### 阶段 3：服务化并冻结接口

以已通过验收的操作为基础实现 FastAPI 薄控制面，生成正式 OpenAPI/JSON Schema，补全调用方/连接/会话绑定、权限、错误码、超时、重放与状态恢复。用独立测试客户端逐条验收接口，包括 `confirm` 超时后查询与跨会话防重。通过后再冻结 `/v1` 契约；不改主系统。

### 阶段 4：最后接入主系统

1. 新增 `BossServiceClient`；
2. 将现有 LoginService 的执行器依赖替换为 HTTP client；
3. 保持现有前端 API 和数据库审计行为；
4. 默认先以 feature flag 关闭，逐个连接灰度；
5. 通过健康检查后才允许 BOSS 入口可用。

### 阶段 5：灰度与退役旧执行器

1. 按连接灰度，验证主系统权限与审批、归档保存、确认结果和审计映射；
2. 回退只影响新任务，已经 `submitting` 或 `unknown` 的任务留在原执行链路核对，禁止切回 Docker 重发；
3. Windows 服务独立验收、主系统联调及灰度稳定后，才退役旧 BOSS Docker 入口；其他 Docker 服务不在范围内。

## 13. 验收标准

### 接口验收

- 未带 token 返回 401；错误 token 返回 401；
- session scope 不一致返回 409；
- 重复 `Idempotency-Key` 不重复创建或提交；
- 过期 frame、过期 digest 和错误 generation 被拒绝；
- 服务重启后不伪造活跃浏览器，未确认的 session 标记为 `recovery_required`；
- `/health`、`/ready` 不泄露 token 或 profile 信息。

### Windows 执行器验收

- 无 Docker、无虚拟机、无 X11 仍能启动 Chromium；
- 不同账号的 profile 和进程树互不影响，同一账号跨进程互斥；
- 服务关闭后浏览器进程和子进程全部退出；
- 固定账号 profile 正常重启后保留浏览器登录数据；显式 DPAPI 备份只能在正常关闭后、释放账号锁前生成；
- 断网、浏览器崩溃和服务强制退出不会自动重复发布。

### BOSS 真实验收

- 真实二维码可以展示并完成扫码；
- 短信登录只有用户明确请求时发送一次；
- 登录身份由用户核对 recruiter/company 后保存；
- 职位四类招聘类型和平台真实字段回读通过；
- prepare 不点击最终发布；
- confirm 只点击一次；
- 发布响应丢失后显示 `unknown`，不自动重试；
- inspect 只读且不能把同名岗位当作本次结果。

## 14. 风险和未决事项

1. **BOSS 页面变化**：DOM、登录流程和发布字段可能变化，必须保留唯一定位、回读和暂停策略。
2. **Windows 浏览器差异**：需要实际验收系统 Chrome 与 Playwright Chromium；默认不复用用户正在使用的 Chrome profile。
3. **登录态迁移**：Linux 容器 profile 不能保证直接恢复到 Windows；首次切换建议重新扫码，当前工作台不会导入旧 profile。
4. **安全边界**：Windows 本机服务不能获得“容器级隔离”；必须使用低权限服务账户、独立 profile、Job Object、网络 allowlist 和本机 token。
5. **发布不确定性**：提交后无响应不能推断失败，必须维持 `unknown` 并人工核对。
6. **部署模式**：本设计默认单机单实例；多机和高并发需要重新设计会话租约与执行器调度，不在首版范围内。
7. **消息和简历抓取**：当前明确不开放，不能因为接口预留就宣称已支持。

## 15. 结论

推荐顺序：**提取 Docker 中的 BOSS 能力 → Windows 独立完善并验收 → 封装 FastAPI 并冻结接口 → 主系统接入与灰度**。平台保留权限、审批、审计及加密归档；BOSS 服务不读取平台数据库。独立 Windows 入口不改变旧调用链，旧 Docker 执行器仍保留。
