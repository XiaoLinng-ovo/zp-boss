# Windows 独立 BOSS 招聘

这是原项目 `apps/boss-service` 的独立副本。执行代码、测试和离线页面夹具保持原样，不需要 Docker、主站或 PostgreSQL。独立 API、登录脚本和 CLI 工作台共享同一套 `%LOCALAPPDATA%\SmartRecruit-Boss-Standalone\SmartRecruit-Boss` 账号数据目录。

## 打开 Chrome

在本目录用 PowerShell 运行：

```powershell
.\Start-BossLogin.ps1 -Account boss-test
```

请使用实际账号别名。脚本继续使用原来的本机浏览器资料，不复制 Cookie；不要在两处同时打开同一个账号。Chrome 打开后由你操作。登录页阶段只建立 browser-level CDP，不附加 page CDP；工作台约每 0.5 秒把 BOSS 会话 Cookie 用当前 Windows 用户的 DPAPI 加密保存到该账号目录，关闭 Chrome（或按 Ctrl+C）后下次可直接复用。

## 启动本机 API

在 PowerShell 7.4 或更新版本中运行：

```powershell
.\Start-BossApi.ps1
.\Start-BossApi.ps1 -Check
```

默认只监听 `127.0.0.1:8411`。API 的令牌位于 `%LOCALAPPDATA%\SmartRecruit-Boss-Standalone`，账号 profile 位于其下的 `SmartRecruit-Boss`；`Start-BossLogin.ps1`、API 和 CLI 工作台默认使用同一个账号 profile。账号管理、扫码/短信、职位预填、人工确认发布、结果查询和只读核对的接口见 [README](README.md)。不迁移原来的发布回执；对之前状态不明的发布，先到 BOSS 核对，不要在新服务重发。

`POST /v1/accounts/{key}/browser` 会用普通 Chrome 打开该账号的固定 profile，并直接进入 BOSS 招聘入口。登录页阶段不附加 page WebSocket，因此不会触发 BOSS 登录页的反调试 `history.back()`；用户在普通 Chrome 中完成登录。需要时也可调用 `POST /v1/accounts/{key}/login/open`（`{"entry":"recruiter"}`）重新打开入口。

API 通过普通 Chrome + 原生 CDP 运行，不使用 Playwright；登录页阶段不会附加 page CDP。若窗口状态异常，先用 `DELETE /v1/accounts/{key}/browser` 正常关闭该账号窗口，再用普通 Chrome 打开 **同一套 API 账号资料**：

```powershell
.\Start-BossLogin.ps1 -Account boss-test -Standalone
```

手动登录、等待一次自动快照并关闭该 Chrome 之后，再通过 API 打开同一别名并核验。不要同时打开同一账号，也不要复制 Cookie；平台不一定接受重开的会话。核验并人工确认招聘者与公司后，`POST /v1/accounts/{key}/jobs/list` 会返回当前可见的一页职位，不自动翻页。

本机 API 要求 Bearer 鉴权。同一 Windows 用户可在自己的 API 客户端加载令牌，请勿打印或分享：

```powershell
$credential = Join-Path $env:LOCALAPPDATA 'SmartRecruit-Boss-Standalone\api-token.dpapi'
$secret = ConvertTo-SecureString (Get-Content -LiteralPath $credential -Raw).Trim()
$token = [System.Net.NetworkCredential]::new('', $secret).Password
$headers = @{ Authorization = "Bearer $token" }
Invoke-RestMethod http://127.0.0.1:8411/v1/health -Headers $headers
```

组织权限、业务审批、数据库和前端仍在原项目中。平台接入用的 RPC 代码保留；上面的脚本只启动独立账号 API，不启动或切换主站。

## 重建环境和测试

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-windows.txt
$env:BOSS_WINDOWS_BROWSER_TESTS = '1'
.\.venv\Scripts\python.exe -B -m unittest discover -s tests
```

打开实际账号和离线浏览器测试都需要系统已安装 Chrome；不再下载或依赖 Playwright Chromium。
