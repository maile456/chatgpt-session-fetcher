# ChatGPT Session Fetcher

<p align="center">
  <strong>Automated ChatGPT Web Session (<code>/api/auth/session</code>) Fetcher via Password + TOTP 2FA</strong><br>
  Modern Dark WebUI · Programmatic REST API · 1s Cookie Refresh · SQLite WAL · SSE Real-time Sync · Built-in Two-Hop Proxy Chain
</p>

## ✨ Features

- **Password + TOTP 2FA Auto-Login**: Paste `email----password----2fa` (also supports `====` and `|` separators, plus `otpauth://` URIs) and automatically log into ChatGPT Web to extract the full `https://chatgpt.com/api/auth/session` JSON (`accessToken`, `expires`, `planType`, `user`, `account`) and `__Secure-next-auth.session-token` cookie.
- **1-Second Cookie Refresh**: Once `__Secure-next-auth.session-token` is captured, refresh `accessToken` in ~1 second via `curl_cffi` without repeating password + 2FA login.
- **WebUI + Programmatic REST API**:
  - Clean modular WebUI with batch import, real-time SSE progress streaming, per-account clickable logs, Session JSON inspector, and one-click JSON/TXT export.
  - Synchronous REST API (`/api/v1/fetch`, `/api/v1/refresh`, `/api/v1/session/<email>`) with optional `Authorization: Bearer <API_TOKEN>` protection.
- **SQLite (WAL) Single Source of Truth**: Atomic row-level updates, zero JSON corruption, safe under multi-threaded Waitress + concurrent batch workers.
- **Built-in Single-Process Two-Hop Proxy Chain**: Route residential proxies through a local first-hop proxy (e.g. Clash / Mihomo) with automatic 60s bad-hop cooldown, strict HTTP 200 checks, and zero extra subprocesses.
- **Smart Proxy Health Router**: Automatic cooldown on failing proxies, LRU selection, and per-account retry exclusion.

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
# Install a browser engine (Playwright Chromium or CloakBrowser)
pip install playwright && playwright install chromium
# Or: pip install cloakbrowser

cp .env.example .env
python app.py
```

Open **http://127.0.0.1:5020** in your browser.

## 🔌 REST API

If `API_TOKEN` is configured in `.env`, pass `Authorization: Bearer <API_TOKEN>` (or `X-API-Key: <API_TOKEN>`).

### 1. Fetch Web Session (`POST /api/v1/fetch`)

```bash
curl -X POST http://127.0.0.1:5020/api/v1/fetch \
  -H "Content-Type: application/json" \
  -d '{"line": "alice@example.com----YourPassword----JBSWY3DPEHPK3PXP"}'
```

Response:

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

### 2. Fast 1s Cookie Refresh (`POST /api/v1/refresh`)

```bash
curl -X POST http://127.0.0.1:5020/api/v1/refresh \
  -H "Content-Type: application/json" \
  -d '{"email": "alice@example.com"}'
```

### 3. Get Stored Session (`GET /api/v1/session/<email>`)

```bash
curl http://127.0.0.1:5020/api/v1/session/alice@example.com
```

## 🧪 Running Tests

```bash
pytest -q
```

## 📄 License

[MIT](LICENSE)
