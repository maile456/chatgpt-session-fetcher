# ChatGPT Session Fetcher

<p align="center">
  <strong>Protocol-level ChatGPT Web Session (<code>/api/auth/session</code>) Fetcher via Password + TOTP 2FA</strong><br>
  Pure HTTP · No browser · No Playwright · No CloakBrowser · 1s Cookie Refresh · SQLite WAL · SSE Real-time Sync · Built-in Two-Hop Proxy Chain
</p>

## ✨ Features

- **100% 协议登录（无浏览器）**：仅用 `curl_cffi` 的 Chrome TLS 指纹发 HTTP 请求，按真实前端顺序走完 NextAuth → OAuth → Sentinel → 密码 → TOTP → 回调，拿到完整 `https://chatgpt.com/api/auth/session` JSON（`accessToken`、`expires`、`planType`、`user`、`account`）与 `__Secure-next-auth.session-token` Cookie。不启动 Chromium，不需要 Node.js，不需要任何浏览器引擎。
- **纯 Python Sentinel PoW**：内置 sdk.js 同源算法（25 槽指纹数组 → base64 → FNV-1a 哈希 → `~S` 后缀），自动求解 `proofofwork` 挑战并组装 `openai-sentinel-token` / `openai-sentinel-so-token`。
- **1-Second Cookie Refresh**：拿到 `__Secure-next-auth.session-token` 后，1 秒内刷新 `accessToken`，不必重复密码 + 2FA。
- **WebUI + Programmatic REST API**：批量导入、SSE 实时进度、单账号日志、Session JSON 检查器、一键导出；`/api/v1/fetch`、`/api/v1/refresh`、`/api/v1/session/<email>` 支持 `Authorization: Bearer <API_TOKEN>`。
- **SQLite (WAL) 单一事实源**：行级原子更新，多线程 Waitress + 并发 worker 下不坏 JSON。
- **内置单进程二跳代理链 + 代理健康路由**：住宅代理经本地 Clash/Mihomo 第一跳中转，60s 坏节点冷却。

## 🔗 协议链路

每次登录固定按下列顺序执行，失败点会带明确错误码：

| # | 请求 | 作用 |
|---|------|------|
| 1 | `GET  chatgpt.com/api/auth/providers` | 预热 NextAuth 会话，验证连通性 |
| 2 | `GET  chatgpt.com/api/auth/csrf` | 取 `csrfToken` |
| 3 | `POST chatgpt.com/api/auth/signin/openai` | 拿 authorize URL（带 `ext-oai-did` / `login_hint`） |
| 4 | `GET  auth.openai.com/oauth/authorize?...` | 只取 302 + `Set-Cookie`（建立 auth 会话），**不跟进 HTML 页面** |
| 5 | `POST sentinel.openai.com/backend-api/sentinel/req` | 按 flow 取挑战（`authorize_continue` / `password_verify` / `mfa_verify`） |
| 6 | `POST auth.openai.com/api/accounts/authorize/continue` | 提交邮箱 |
| 7 | `POST auth.openai.com/api/accounts/password/verify` | 提交密码 |
| 8 | `POST auth.openai.com/api/accounts/mfa/issue_challenge` + `mfa/verify` | 提交 TOTP（账号未启用 2FA 时自动跳过） |
| 9 | 逐跳跟随 → `chatgpt.com/api/auth/callback/openai?code=…` | 换取 NextAuth 会话 |
| 10 | `GET chatgpt.com/api/auth/session` | 读取 `accessToken` + 会话 Cookie（自动拼接 NextAuth 分块 Cookie） |

团队账号会在第 9 步前自动 `POST workspace/select`。

### 为什么只打 API、不碰 HTML 页面

`auth.openai.com` 的 `/log-in`、`/log-in/password`、`/email-verification` 这些 **HTML 页面**由 Cloudflare JS 挑战保护，纯 HTTP 请求会拿到 `403 Just a moment...`，还会把 `cf_*` 状态写进 CookieJar 拖累后续请求。而 `authorize/continue`、`password/verify`、`mfa/verify` 都是 **XHR 接口**，只校验 `oai-client-auth-session` Cookie 与 `openai-sentinel-token`，不走挑战。

因此协议实现里：`/oauth/authorize` 只读它的 **302 和 Set-Cookie** 就停手，绝不跟随进页面。这是能跑通的关键——跟进去就会 403。

### 实测

真实账号全链路 **16.5s / 20.5s** 两次均成功，`accessToken` 2089 字符、`session_token` 4479 字符（NextAuth 分块 Cookie 已拼接），`planType=plus`；随后 `refresh_with_cookie` 复用该 Cookie 刷新成功（2.65s 含 TLS 建连）。

### 错误码

| code | 含义 | 是否重试 |
|------|------|----------|
| `challenge_blocked` | 命中 Cloudflare 安全校验 | 是（换代理重试） |
| `proxy_error` / `http_5xx` / `http_429` | 网络或边缘节点临时故障 | 是 |
| `turnstile_required` | 服务端要求交互式 Turnstile，协议通道无法完成 | 否 |
| `password_flow_unavailable` | 该账号被强制走邮箱验证码登录 | 否 |
| `phone_required` | 该账号要求手机号验证 | 否 |
| `totp_factor_missing` / `totp_invalid` | 2FA 因子或验证码异常 | 否 |
| `cookie_expired` | 刷新时 Cookie 已失效，需要重新登录 | 否 |

## 🚀 Quick Start

```bash
git clone https://github.com/maile456/chatgpt-session-fetcher.git
cd chatgpt-session-fetcher

python -m venv .venv
# Windows
.venv\Scripts\activate
# Linux / macOS
source .venv/bin/activate

pip install -r requirements.txt
cp .env.example .env
python app.py
```

打开 **http://127.0.0.1:5020**。依赖只有 Flask / waitress / curl_cffi / pyotp / python-dotenv，**不再需要 `playwright install chromium`**。

## ⚙️ 关键配置（`.env`）

| Key | 默认 | 说明 |
|-----|------|------|
| `BROWSER_LOCALE` | 空（= us） | 协议画像地区：`us` / `jp` / `sg` / `hk` / `tw` / `gb` / `de`，决定 `navigator.language`、时区与 `Accept-Language` |
| `FINGERPRINT_UA` | 空 | 覆盖 User-Agent（留空使用 Chrome 131 / macOS 桌面画像） |
| `SENTINEL_SV` | `20260219f9f6` | Sentinel `sdk.js` 版本，用于挑战 `sv` 与 referer |
| `SENTINEL_MAX_POW_ATTEMPTS` | `500000` | PoW 暴力求解上限 |
| `REQUEST_TIMEOUT` | `30` | 单请求超时（秒） |
| `PROXY_POOL` | 空 | JSON 数组或逗号分隔代理（直连留空） |
| `API_TOKEN` | 空 | 设置后 REST API 需 `Authorization: Bearer <token>` |

## 🔌 REST API

```bash
curl -X POST http://127.0.0.1:5020/api/v1/fetch \
  -H "Content-Type: application/json" \
  -d '{"line": "alice@example.com----YourPassword----JBSWY3DPEHPK3PXP"}'
```

```json
{
  "ok": true,
  "email": "alice@example.com",
  "plan_type": "plus",
  "expires": "2026-12-19T00:00:00.000Z",
  "accessToken": "eyJhbGciOi...",
  "session_token": "eyJhbGciOi...",
  "session": { "...": "full /api/auth/session payload" }
}
```

```bash
curl -X POST http://127.0.0.1:5020/api/v1/refresh -H "Content-Type: application/json" -d '{"email": "alice@example.com"}'
curl http://127.0.0.1:5020/api/v1/session/alice@example.com
```

## 🧪 Running Tests

```bash
pytest -q
```

测试覆盖 Sentinel 指纹/PoW、页面状态解析、TOTP 因子提取、分块 Cookie 拼接，以及一条完整的 mock 协议登录链路（含 Cloudflare 拦截与免密账号分支）。

## 🩺 排障

- **总是 `challenge_blocked`**：出口 IP 被风控，换住宅代理；`BROWSER_LOCALE` 建议与出口国家一致。
- **`turnstile_required`**：该账号/该 IP 被要求交互式人机校验，协议通道无法绕过，需要换出口或人工过检一次。
- **`password_flow_unavailable`**：账号已被强制邮箱验证码登录，密码通道不可用。
- **`authorize` 落点异常**：确认 `SENTINEL_SV` 与当前 `sdk.js` 版本一致（`https://sentinel.openai.com/sentinel/<sv>/sdk.js`）。

## 📄 License

[MIT](LICENSE)
