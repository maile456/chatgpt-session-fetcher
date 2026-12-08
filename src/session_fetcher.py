"""ChatGPT Web Session Fetcher (Password + TOTP 2FA & Cookie Refresh).

Fetches https://chatgpt.com/api/auth/session JSON and the
`__Secure-next-auth.session-token` cookie via:
1. Fast 1-second cookie refresh (`refresh_with_cookie`) using curl_cffi.
2. Full Password + TOTP 2FA web login via Playwright / CloakBrowser.
"""
from __future__ import annotations

import importlib.util
import json
import os
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable
from urllib.parse import urlparse

from curl_cffi import requests as cffi_requests

from .totp import current_totp

CHATGPT_ORIGIN = "https://chatgpt.com"
SESSION_URL = f"{CHATGPT_ORIGIN}/api/auth/session"
LOGIN_URL = f"{CHATGPT_ORIGIN}/auth/login"
SESSION_COOKIE_NAME = "__Secure-next-auth.session-token"


class FetchError(RuntimeError):
    """Structured fetch failure with retryable classification."""

    def __init__(self, message: str, *, code: str = "fetch_failed", retryable: bool = False):
        super().__init__(message)
        self.code = code
        self.retryable = retryable


@dataclass
class FetchResult:
    session: dict[str, Any]
    session_token: str
    driver: str


def browser_engine_available() -> tuple[str | None, str]:
    """Return ('cloak'|'playwright', '') if an automation browser is installed."""
    if importlib.util.find_spec("cloakbrowser") is not None:
        return "cloak", ""
    if importlib.util.find_spec("playwright") is not None:
        return "playwright", ""
    return None, "未安装 playwright 或 cloakbrowser（请运行 pip install playwright && playwright install chromium）"


def _playwright_proxy_dict(proxy_url: str) -> dict[str, str] | None:
    text = str(proxy_url or "").strip()
    if not text:
        return None
    parsed = urlparse(text)
    if not parsed.hostname or not parsed.port:
        return None
    out: dict[str, str] = {"server": f"{parsed.scheme}://{parsed.hostname}:{parsed.port}"}
    if parsed.username:
        out["username"] = parsed.username
    if parsed.password:
        out["password"] = parsed.password
    return out


class SessionFetcher:
    """Stateless ChatGPT web session fetcher supporting cookie refresh & browser 2FA login."""

    def __init__(self, *, timeout_seconds: int = 30, headless: bool = True, cloak_license_key: str = ""):
        self.timeout_seconds = max(10, int(timeout_seconds))
        self.headless = bool(headless)
        self.cloak_license_key = str(cloak_license_key or "").strip()
        # Free CloakBrowser allows 1 concurrent session; guard with a lock when no license key.
        self._free_browser_lock = threading.Semaphore(1)

    def refresh_with_cookie(
        self,
        session_token: str,
        *,
        proxy: str = "",
        log: Callable[[str], None] | None = None,
    ) -> FetchResult:
        """Fast 1-second refresh of /api/auth/session using __Secure-next-auth.session-token."""
        token = str(session_token or "").strip()
        if not token:
            raise FetchError("缺少 __Secure-next-auth.session-token Cookie", code="missing_cookie")
        if log:
            log("使用已有 session-token Cookie 快速刷新 /api/auth/session ...")
        proxies = {"http": proxy, "https": proxy} if proxy else None
        try:
            resp = cffi_requests.get(
                SESSION_URL,
                impersonate="chrome131",
                cookies={SESSION_COOKIE_NAME: token},
                headers={
                    "Accept": "application/json",
                    "Referer": f"{CHATGPT_ORIGIN}/",
                },
                proxies=proxies,
                timeout=self.timeout_seconds,
            )
        except Exception as exc:
            raise FetchError(f"网络/代理请求失败: {type(exc).__name__}: {exc}", code="proxy_error", retryable=True) from exc

        if resp.status_code in {403, 429, 502, 503, 504}:
            raise FetchError(f"刷新接口返回 HTTP {resp.status_code}", code=f"http_{resp.status_code}", retryable=True)
        if resp.status_code != 200:
            raise FetchError(f"刷新接口返回 HTTP {resp.status_code}", code="http_error", retryable=False)

        try:
            data = resp.json()
        except Exception as exc:
            raise FetchError("响应不是有效的 JSON", code="invalid_json", retryable=True) from exc

        if not isinstance(data, dict) or not data.get("accessToken"):
            raise FetchError("Cookie 已失效或过期，需要重新用账号密码 + 2FA 登录", code="cookie_expired", retryable=False)

        new_cookie = str(resp.cookies.get(SESSION_COOKIE_NAME) or token).strip()
        if log:
            log("Cookie 刷新成功，已获取最新 accessToken")
        return FetchResult(session=data, session_token=new_cookie, driver="cookie_refresh")

    def login_password_totp(
        self,
        *,
        email: str,
        password: str,
        totp_secret: str,
        proxy: str = "",
        preferred_driver: str = "auto",
        cancel_event: threading.Event | None = None,
        stage_cb: Callable[[str], None] | None = None,
        log: Callable[[str], None] | None = None,
    ) -> FetchResult:
        """Complete ChatGPT web login with email + password + TOTP 2FA and extract /api/auth/session."""
        def _log(msg: str) -> None:
            if log:
                log(msg)

        def _stage(name: str) -> None:
            if stage_cb:
                stage_cb(name)

        def _check_cancel() -> None:
            if cancel_event is not None and cancel_event.is_set():
                raise FetchError("任务已手动取消", code="cancelled", retryable=False)

        engine, err = browser_engine_available()
        if engine is None:
            raise FetchError(err, code="missing_browser", retryable=False)
        if preferred_driver in {"cloak", "playwright"}:
            if preferred_driver == "cloak" and importlib.util.find_spec("cloakbrowser") is not None:
                engine = "cloak"
            elif preferred_driver == "playwright" and importlib.util.find_spec("playwright") is not None:
                engine = "playwright"

        use_lock = engine == "cloak" and not self.cloak_license_key
        acquired = False
        try:
            if use_lock:
                _stage("等待浏览器槽位")
                while not self._free_browser_lock.acquire(timeout=0.5):
                    _check_cancel()
                acquired = True

            _check_cancel()
            _stage("启动浏览器")
            _log(f"启动 {engine} 浏览器（headless={self.headless}, proxy={proxy or 'direct'}）")
            return self._run_browser_login(
                engine=engine,
                email=email,
                password=password,
                totp_secret=totp_secret,
                proxy=proxy,
                cancel_event=cancel_event,
                stage_cb=_stage,
                log=_log,
            )
        finally:
            if acquired:
                self._free_browser_lock.release()

    def _run_browser_login(
        self,
        *,
        engine: str,
        email: str,
        password: str,
        totp_secret: str,
        proxy: str,
        cancel_event: threading.Event | None,
        stage_cb: Callable[[str], None],
        log: Callable[[str], None],
    ) -> FetchResult:
        proxy_cfg = _playwright_proxy_dict(proxy)
        browser = None
        pw_cm = None
        try:
            if engine == "cloak":
                import cloakbrowser

                launch_kwargs: dict[str, Any] = {"headless": self.headless}
                if proxy_cfg:
                    launch_kwargs["proxy"] = proxy_cfg
                if self.cloak_license_key:
                    os.environ["CLOAK_LICENSE_KEY"] = self.cloak_license_key
                browser = cloakbrowser.launch(**launch_kwargs)
                context = browser.new_context(viewport={"width": 1280, "height": 820})
            else:
                from playwright.sync_api import sync_playwright

                pw_cm = sync_playwright().start()
                launch_kwargs = {"headless": self.headless}
                if proxy_cfg:
                    launch_kwargs["proxy"] = proxy_cfg
                browser = pw_cm.chromium.launch(**launch_kwargs)
                context = browser.new_context(viewport={"width": 1280, "height": 820})

            page = context.new_page()
            page.set_default_timeout(self.timeout_seconds * 1000)

            stage_cb("打开登录页")
            log("访问 https://chatgpt.com/auth/login")
            page.goto(LOGIN_URL, wait_until="domcontentloaded")
            time.sleep(1.5)

            # Click "Log in" button if landing page appears
            for selector in ('button[data-testid="login-button"]', 'button:has-text("Log in")', 'button:has-text("登录")'):
                try:
                    btn = page.locator(selector).first
                    if btn.is_visible(timeout=2000):
                        btn.click()
                        break
                except Exception:
                    continue

            if cancel_event and cancel_event.is_set():
                raise FetchError("任务已手动取消", code="cancelled", retryable=False)

            stage_cb("输入邮箱")
            log("等待邮箱输入框...")
            email_input = page.locator('input[type="email"], input[name="email"], input[name="username"]').first
            email_input.wait_for(state="visible", timeout=20000)
            email_input.fill(email)
            page.locator('button[type="submit"], button:has-text("Continue")').first.click()
            log("已提交邮箱")

            if cancel_event and cancel_event.is_set():
                raise FetchError("任务已手动取消", code="cancelled", retryable=False)

            stage_cb("输入密码")
            pwd_input = page.locator('input[type="password"], input[name="password"]').first
            pwd_input.wait_for(state="visible", timeout=20000)
            pwd_input.fill(password)
            page.locator('button[type="submit"], button:has-text("Continue")').first.click()
            log("已提交密码")

            if cancel_event and cancel_event.is_set():
                raise FetchError("任务已手动取消", code="cancelled", retryable=False)

            # Handle TOTP 2FA if prompted
            stage_cb("提交 2FA 验证码")
            totp_input = page.locator(
                'input[name="code"], input[autocomplete="one-time-code"], input[inputmode="numeric"]'
            ).first
            try:
                totp_input.wait_for(state="visible", timeout=15000)
                code = current_totp(totp_secret)
                totp_input.fill(code)
                page.locator('button[type="submit"], button:has-text("Continue")').first.click()
                log("已提交 6 位 TOTP 2FA 验证码")
            except Exception:
                log("未出现 TOTP 输入框，检查是否已直接登录...")

            stage_cb("等待回调与提取 Session")
            deadline = time.monotonic() + max(25.0, float(self.timeout_seconds))
            session_data: dict[str, Any] | None = None
            session_token = ""

            while time.monotonic() < deadline:
                if cancel_event and cancel_event.is_set():
                    raise FetchError("任务已手动取消", code="cancelled", retryable=False)
                current_url = str(page.url or "")
                if current_url.startswith(CHATGPT_ORIGIN) and "/auth/" not in current_url:
                    cookies = context.cookies([CHATGPT_ORIGIN])
                    for c in cookies:
                        if c.get("name") == SESSION_COOKIE_NAME and c.get("value"):
                            session_token = str(c["value"])
                            break
                    raw = page.evaluate(
                        """async () => {
                            const r = await fetch('/api/auth/session', { credentials: 'include' });
                            return { status: r.status, text: await r.text() };
                        }"""
                    )
                    if isinstance(raw, dict) and raw.get("status") == 200:
                        try:
                            parsed = json.loads(raw.get("text") or "{}")
                        except Exception:
                            parsed = {}
                        if isinstance(parsed, dict) and parsed.get("accessToken"):
                            session_data = parsed
                            break
                time.sleep(1.0)

            if not session_data:
                last_url = str(page.url or "")
                if "challenge" in last_url.lower() or "cloudflare" in (page.title() or "").lower():
                    raise FetchError(f"触发安全验证拦截 ({last_url})", code="challenge_blocked", retryable=True)
                raise FetchError(f"未能获取到有效的 /api/auth/session（当前页面: {last_url}）", code="session_missing", retryable=True)

            log("成功提取 /api/auth/session 与 session-token Cookie")
            return FetchResult(session=session_data, session_token=session_token, driver=engine)
        except FetchError:
            raise
        except Exception as exc:
            text = f"{type(exc).__name__}: {exc}"
            retryable = any(k in text.lower() for k in ("timeout", "proxy", "err_tunnel", "err_connection", "net::"))
            raise FetchError(text, code="browser_error", retryable=retryable) from exc
        finally:
            try:
                if browser is not None:
                    browser.close()
            except Exception:
                pass
            try:
                if pw_cm is not None:
                    pw_cm.stop()
            except Exception:
                pass
