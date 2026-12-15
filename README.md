# BOSS 执行核心

这是 [BOSS 独立服务设计](boss-fastapi-service-design.md) 的独立执行包：从旧 Docker 执行器抽出核心逻辑，增加 Windows 原生 Chromium 验收入口。不需要 Docker、主系统或外部数据库，提供仅监听本机的 FastAPI。部署与启动见 [快速开始](QUICKSTART.md)。真实 BOSS 页面仍需授权账号在线验收。

当前推荐的 Windows 运行模型是“一个账号别名对应一个固定浏览器环境”：`workbench --account <alias>`、`Start-BossLogin.ps1` 和独立 API 都使用 `%LOCALAPPDATA%\SmartRecruit-Boss-Standalone\SmartRecruit-Boss\accounts\<alias>\browser-profile`（可由 `BOSS_LOCAL_DATA_ROOT` 覆盖），同一账号同时只能有一个工作进程。正常退出后再次启动继续使用该目录中的 Cookie、Local Storage 和其他受支持的登录数据；不会自动导入旧归档，也不会把不同账号合并到同一 profile。异常退出会留下恢复标记；账号锁释放且确认该 profile 无浏览器进程后，可直接重新打开原环境。原生 CDP runner 还会通过 browser-level `Storage.getCookies` 定时快照 `zhipin.com` / `bosszhipin.com` Cookie，写入账号目录的 `session-cookies.dpapi`（当前 Windows 用户 DPAPI 加密），下次启动通过 browser-level `Storage.setCookies` 恢复；登录页本身不附加 page CDP，也不会因此触发 BOSS 的反调试跳转。`--recover` 作为旧命令兼容参数保留。

## 原有能力与提取结果

| 现有 BOSS 能力 | 独立包代码与边界 |
| --- | --- |
| 切换扫码/短信登录，识别登录或人工验证状态；用户明确要求时发送短信、输码后单次尝试登录 | `sms_login.py`、`accessibility.py`。扫码画面以及点击、焦点、粘贴等真实操作由浏览器适配层提供。 |
| 登录会话状态、截图、受限输入、过期、关闭和身份确认 | `session.py`、`protocol.py`。固定会话用途，登录输入需适配器核验当前目标；用户确认的招聘者和公司是人工声明，不替代平台归属验证。 |
| 登录态归档导入/导出 | `profile.py`。仅允许选定的浏览器配置文件，保留归档大小和数量上限，拒绝不兼容的归档路径。恢复须使用新建的空、私有工作目录，失败后放弃整个目录。归档可互读不代表运行中的浏览器登录态可跨系统复用。 |
| 社招、校招、实习、兼职四类职位，填写薪资和类型专用字段，回读平台字段、招聘者和公司 | `publication.py`、`publication_details.py`、`browser_form.py`、`boss_form.py`。浏览器表单通过 Chrome CDP 定位执行，不再依赖 Playwright。 |
| 人工确认后单次提交，回执丢失按不确定处理 | `publication.py`。填表不发布；确认前再回读；单实例确认摘要一次性消费。独立工作台在提交前写入 SQLite，按发布 ID 跨重启防重。电话交换助手仅按用户选择处理已有权益，不执行付费。 |
| 按职位名称在「全部」状态列表中只读核对 | `publication_inspection.py`。能返回候选行和状态证据，但同名职位不能证明本次提交成功。 |

旧主系统里的企业权限、连接和账号归属、加密归档、岗位草稿、审批及审计仍留在原处。简历抓取、自动沟通/消息、定时发布和 BOSS 官方 API 不属于此次抽离范围。没有迁移 Docker 数据卷、真实账号资料、Node broker 或 Linux 进程控制；原调用链未切换。

## 接口边界

`ports.py` 提供 `DesktopBackend`、`AccessibleSurface` 以及临时页面节点失效异常 `SurfaceChanged`。适配器负责会话隔离、可信页面及输入目标核验、独占进程的生命周期和 `profile_ready` 的正常关停证明。`DesktopSession.handle()` 保留内部请求形状。本地 HTTP 入口是 `boss_service.local_api`，使用本文下方的独立账号路由，设计文档中的跨系统会话路由留待后续需求明确。

和旧执行器相比，新包的发布和核对会话拒绝通用输入和截图。诊断默认不开启，启用时必须显式提供私有目录。这些是有意收紧的行为，不做旧接口的无条件替换。

## Windows 本地验收

### 每账号保存与管理

每个本机账号别名定位到 `%LOCALAPPDATA%\SmartRecruit-Boss-Standalone\SmartRecruit-Boss\accounts\<alias>\browser-profile`。首次登录和后续打开使用相同别名，即可复用该环境内的平台登录资料。账号 A、B 使用各自的目录和进程锁。

在本目录运行账号管理命令。

```powershell
.\.venv\Scripts\python.exe -m boss_service.browser accounts add --account recruiter-a --label '招聘账号A'
.\.venv\Scripts\python.exe -m boss_service.browser accounts add --account recruiter-b --label '招聘账号B'
.\.venv\Scripts\python.exe -m boss_service.browser accounts list
.\.venv\Scripts\python.exe -m boss_service.browser accounts show --account recruiter-a
.\.venv\Scripts\python.exe -m boss_service.browser login --account recruiter-a
.\.venv\Scripts\python.exe -m boss_service.browser accounts disable --account recruiter-a
.\.venv\Scripts\python.exe -m boss_service.browser accounts enable --account recruiter-a
```

### 日常登录与重开

`login` 默认使用普通系统 Chrome 打开官网「我要招聘」入口 `/web/user/?intent=1`，由同一套原生 CDP runner 托管。要求显式指定 `--account`；`native-login` 是兼容别名。若需打开通用登录页，添加 `--general-entry`。独立脚本会自动使用与 API 相同的数据目录；`-Standalone` 作为兼容参数保留，并强制切换到该目录。

```powershell
.\.venv\Scripts\python.exe -m boss_service.browser login --account boss-test
```

在 Chrome 中完成扫码或短信登录，看到招聘后台后等待至少半秒，让工作台完成一次 Cookie 快照；然后关闭该账号的 Chrome 窗口，或在终端按 `Ctrl+C` 正常结束。下次运行同一命令或 API 打开同一别名，会使用原账号 profile 及经过 DPAPI 加密的会话 Cookie；平台仍认可原会话时无需重新扫码。工作台只通过 browser-level WebSocket 读取和恢复 Cookie，不给登录页附加 page CDP；平台服务端会话过期、风控或安全验证仍可能要求重新登录。启动、关闭或历史记录不会被当成已登录，真实状态始终以官网页面及 `verify` 为准。

普通 Chrome、工作台和 FastAPI 的账号浏览器通过同一个 `installed_chrome()` 定位系统 `chrome.exe`，并共用账号锁与固定 profile。运行时使用普通 Chrome 的原生 CDP，不使用 Playwright；登录窗口只使用 browser-level WebSocket 维护会话 Cookie，不向登录页附加 page WebSocket，避免触发 BOSS 登录页的 DevTools 检测。核验、职位读取和发布操作按需连接页面 CDP，结束后断开。系统 Chrome 缺失时返回错误。普通 Chrome 中登录完成后，API 仍需重新核验页面和招聘权限。

官网返回 HTTP 200 不代表招聘后台已就绪，也不能证明登录态仍有效。若页面退回空白或本机状态页，需区分浏览器导航异常和平台会话失效；可以用普通 Chrome 打开同一账号资料进行对照核验。

本机索引 `%LOCALAPPDATA%\SmartRecruit-Boss-Standalone\SmartRecruit-Boss\accounts.sqlite3` 保存 `key`、`label`、`status`、`created_at`、`last_used_at`、`last_ok_at`、`last_error` 和 `fail_count`。`last_ok_at` 表示最近一次招聘端核验成功的时间。再次打开后需用 `verify` 判断当前平台会话。失败只记录规范错误码，核验成功清零失败计数。启用与停用由管理命令执行。

列表的 `worker_state` 为 `not_started`、`idle`、`in_use` 或 `recovery_required`，表示本机租约与恢复标记的快照。启停和浏览器启动共用账号锁，运行中的账号须先从工作台正常退出。异常中断后直接再次打开同一别名；运行进程未退出时保持阻塞。已有安全别名下的 profile 会加入列表，并保留其目录。账号显示名可通过再次 `accounts add` 更新。

账号管理可使用 Python、CLI 或本文所列本机 HTTP 接口。真实 BOSS 登录、页面持久化后重新核验仍需在线验收。

在本目录配置 Python 环境（已有 `.venv` 可跳过新建）：

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e '.[windows]'
.\.venv\Scripts\python.exe -m boss_service.browser workbench --account recruiter-a
```

工作台使用系统 Chrome 和该账号专属 profile。账号浏览器启动后直接进入 BOSS 招聘入口；登录页阶段不附加 page WebSocket，用户直接在普通 Chrome 中扫码或输入短信验证码。工作台内的 `login` 和 `general-login` 也可切换入口。平台要求验证时保留当前页面，由用户处理。`verify` 只核验招聘端页面，求职者会话本身不等于具备招聘者权限。

| 工作台命令 | 行为 |
| --- | --- |
| `status` / `login` | 查看当前页面状态或打开固定登录入口。普通 Chrome 登录页阶段不建立 page CDP；核验、截图和业务操作按需连接后断开。 |
| `screenshot` | 仅截取可识别的登录区域，写入账号目录下新的 `login-*.jpg`。可能含有效二维码，验收后删除，不要分享。 |
| `verify` / `bind 招聘者\|公司` | 核验招聘端登录状态并记录本次人工声明。`bind` 不证明平台账号或组织归属，重启后需重新输入。 |
| `prepare .\draft.json` | 回读招聘者和公司后填写，成功返回 `awaiting_confirmation`、`publicationId`、`digest` 与快照；确认有效期为 120 秒。 |
| `submit 发布ID 确认摘要` / `publication 发布ID` / `cancel` | 确认单次提交、查询本地结果、取消当前确认。一次性 CLI `prepare` 会关闭窗口，仅返回 `prepared_only`；提交需在交互工作台或 HTTP 中完成。 |
| `inspect 职位名称` | 登录核验且有本次人工声明后，按名称只读核对当前环境的职位；不验证组织归属，同名不能证明某次提交成功。 |
| `jobs` | 登录核验且有本次人工声明后，读取职位管理中当前可见的一页，不修改职位或自动翻页。 |
| `exit` / `backup-and-exit` | 正常关闭浏览器并保留固定 profile；后者还要求通过核验和 `bind`，确认浏览器退出后、释放账号锁前，生成 `backup-*.dpapi`。 |

备份只包含允许导出的 profile 文件，并由当前 Windows 用户 DPAPI 加密。工作台不会自动导入备份或旧 `profile.dpapi`，也不把整个运行目录视为加密归档。正常重启后用 `verify` 检查登录态是否仍被平台接受；保留目录不保证平台会话不过期。

真实账号登录持久化、当前网站表单、发布回执及受控出口仍需在线验收。浏览器运行时采用普通 Chrome + 原生 CDP，不依赖 Playwright；真实账号仍需单独完成在线验收。

## 测试

在本目录运行（Python 3.11 及以上）：

```powershell
python -m unittest discover -s tests -q
```

在当前仓库内可以额外启用新旧 mock 差分：

```powershell
$env:BOSS_LEGACY_SOURCE = (Resolve-Path ..\channel-desktop-agent\desktop_agent).Path
python -m unittest discover -s tests -q
Remove-Item Env:BOSS_LEGACY_SOURCE
```

差分比较同一合成输入下的四类职位回读与单次点击、发布回执与异常、短信操作次数、登录帧消费、只读核对、归档双向恢复，以及旧 fixture 的字节一致性。它不启动 Docker、不连接真实 BOSS，也不证明 Windows 浏览器适配或网站当前行为一致。

运行 Windows Chromium 离线验收（可与 `BOSS_LEGACY_SOURCE` 同时启用）：

```powershell
$env:BOSS_WINDOWS_BROWSER_TESTS = '1'
.\.venv\Scripts\python.exe -m unittest discover -s tests -q
Remove-Item Env:BOSS_WINDOWS_BROWSER_TESTS
```

Chromium 用例仅使用本地拦截页面，覆盖固定 profile 重启、运行中会话 Cookie 快照、模拟 Cookie 和 Local Storage 隔离、登录核验与截图、职位预填和只读核对。另有旧归档格式、模拟提交及跨进程账号锁测试。真实账号和职位页面不在离线测试中。


## 独立本机 FastAPI

在本目录安装可选依赖，设置至少 32 个可打印 ASCII 字符的随机密钥，启动独立进程。直接运行模块时默认端口为 8410；本地启动脚本 `Start-BossApi.ps1` 默认使用 8411。两种方式都固定监听 `127.0.0.1`。

```powershell
.\.venv\Scripts\python.exe -m pip install -e '.[windows,api,test]'
$env:BOSS_LOCAL_API_TOKEN = [Convert]::ToHexString([Security.Cryptography.RandomNumberGenerator]::GetBytes(32))
.\.venv\Scripts\python.exe -m boss_service.local_api --port 8410
```

每个请求携带 `Authorization: Bearer <BOSS_LOCAL_API_TOKEN>`。HTTP 响应禁止缓存，拒绝带 Origin 的请求，接口关闭公开文档页。参数校验错误仅返回错误码。所有浏览器对象由各账号专属线程持有，同账号并发操作返回 `BOSS_ACCOUNT_OPERATION_BUSY`。再次请求打开已打开的账号会复用其 worker。关闭及服务退出会等待正在执行的操作结束，再关闭浏览器和释放账号锁。

| 方法与路径 | 请求或用途 |
| --- | --- |
| `GET /v1/health` | 本机服务存活状态 |
| `GET /v1/accounts`、`GET /v1/accounts/{key}` | 账号索引与进程锁快照 |
| `PUT /v1/accounts/{key}` | `{"label":"招聘账号A"}`，创建或更新别名 |
| `PUT /v1/accounts/{key}/status` | `{"status":"enabled"}` 或 `disabled` |
| `POST /v1/accounts/{key}/browser` | 打开或复用该账号固定浏览器 |
| `GET /v1/accounts/{key}/browser` | 当前页面状态 |
| `DELETE /v1/accounts/{key}/browser` | 关闭该账号浏览器并保留 profile |
| `POST /v1/accounts/{key}/login/open` | `{"entry":"recruiter"}`，或 `general` |
| `POST /v1/accounts/{key}/login/verify` | 核验当前招聘端登录 |
| `GET /v1/accounts/{key}/login/screenshot` | JPEG 登录区域截图，响应可能含有效二维码 |
| `POST /v1/accounts/{key}/login/mode` | `{"mode":"qr"}`，或 `sms` |
| `POST /v1/accounts/{key}/login/sms/request` | `{"phone":"用户手机号","acceptPolicy":true}`，明确请求发送验证码 |
| `POST /v1/accounts/{key}/login/sms/confirm` | `{"code":"六位验证码"}`，单次登录尝试 |
| `POST /v1/accounts/{key}/identity` | `{"recruiter":"招聘者","company":"公司"}`，记录本次人工核对 |
| `POST /v1/accounts/{key}/publications/prepare` | `{"publicationId":"客户端生成的UUID","content":{...}}`，回读并预填 |
| `POST /v1/accounts/{key}/publications/{publicationId}/confirm` | `{"digest":"预填返回的确认摘要"}`，单次提交 |
| `GET /v1/accounts/{key}/publications/{publicationId}` | 本地发布结果，关闭浏览器后仍可查询已提交记录 |
| `POST /v1/accounts/{key}/publications/cancel` | 取消内存中的未提交确认 |
| `POST /v1/accounts/{key}/jobs/inspect` | `{"title":"职位名称"}`，只读查询平台候选行 |
| `POST /v1/accounts/{key}/jobs/list` | 无请求体。读取当前可见的一页职位，返回 `scope: "visible_page"`、`rows` 和 `jobs`；未识别的字段为 `null`。 |

建议调用顺序为创建账号、打开浏览器、打开招聘入口、用户登录、核验、人工确认招聘者和公司、预填、查看快照、确认发布、查询结果。职位内容采用 `publication.validate_content()` 已有的四类职位字段。

#### 优渥提供参数，BOSS 服务执行

优渥后端提供 BOSS 账号别名、发布 ID 和职位草稿，通过上述本机 FastAPI 接口提交和查结果。登录、浏览器 profile、导航、填表、回读、提交与发布记录均由 BOSS 服务负责。不要在优渥侧传入 Cookie、浏览器路径或页面选择器。优渥展示 `prepare` 返回的 `snapshot`，用户确认后以同一 `publicationId` 和返回的 `digest` 调用 `confirm`，由 Chrome CDP 受控页面提交一次。

`POST /v1/accounts/{key}/publications/prepare` 的社招全职请求示例（仅用于测试）：

```json
{
  "publicationId": "cf237a96-5306-4b18-bba7-f055ffdcdb17",
  "content": {
    "title": "示例招聘专员",
    "description": "负责招聘需求对接和面试安排。",
    "recruitmentType": "social_full_time",
    "employmentType": "full_time",
    "salaryMin": 8000,
    "salaryMax": 12000,
    "salaryMonths": 13,
    "education": "bachelor",
    "experience": "1_3",
    "phoneExchangeAssistant": "disabled"
  }
}
```

本机 HTTP 接口允许省略 `location`，此时保留 BOSS 表单已有地址。地址未就绪时暂停，不代填。相同发布 ID 不得用于不同内容。收到 `unknown` 时先人工核对 BOSS 职位管理，不要重发或换新 ID。

离线联调使用本地 HTML 和普通 Chrome + CDP 模拟延迟出现的「职位管理 → 发布职位 → 发布表单」，核对预填快照、一次提交、重复确认和关闭后的回执查询。该测试不访问 BOSS 官网，也不代表真实账号已能稳定打开职位管理。

发布 ID 由客户端生成并在重试时复用。平台点击前先原子写入本机 SQLite，点击后丢失回执或进程退出时返回 `unknown`，相同发布 ID 的确认请求只返回已有记录。确认摘要保存在当前进程中，有效期 120 秒；取消、换账号身份、执行其他职位操作或重启服务后失效。SQLite 保存账号元数据、发布 ID、内容摘要与结果状态；浏览器持久 Cookie 留在固定 profile 中，session-only Cookie 在正常关闭时通过浏览器级 CDP 读取并写入账号目录下的当前 Windows 用户 DPAPI 加密文件，下次启动恢复。结果不确定时应在原窗口核对，程序不会自动重放点击。

当前 HTTP 功能独立运行。真实 BOSS 账号的扫码/短信登录、关闭重开后的登录有效性及实际职位提交仍需在线验收；离线测试已覆盖账号固定 profile、session-only Cookie 恢复和恢复后单页约束，但不能替代真实平台风控与账号会话验收。

### 主站 Windows 原生接入

在发布候选的独立运行配置中设置 `CHANNEL_DESKTOP_TRANSPORT=native`、`BOSS_LOCAL_API_ENDPOINT=http://127.0.0.1:8410` 和 `BOSS_LOCAL_API_TOKEN_FILE`（仅运行用户可读的绝对路径）。
`runtime:start` 在数据库和发布预检查通过后，从封存版本启动原生执行器；Python 依赖来自主工作区的虚拟环境，也可以通过 `BOSS_NATIVE_PYTHON` 指定已安装依赖的绝对路径。端口被占用或版本不符时停止启动，不接管其他进程，不回退到 Docker。

迁移后还需通过数据库维护审批确认本机 OCR 地址、BOSS 渠道及发布开关，不能依赖旧环境变量覆盖迁移默认值。旧执行器的浏览器归档不会导入 Windows；使用同一个 Windows 运行账户，首次重新登录并核验。关闭不明时保留数据库租约，先核对原浏览器和待确认的发布结果。
