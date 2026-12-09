"""Flask WebUI + REST API + SSE application for ChatGPT Session Fetcher."""
from __future__ import annotations

import hmac
import json
import secrets
import threading
import time
from pathlib import Path
from typing import Any

from flask import (
    Flask,
    Response,
    jsonify,
    redirect,
    render_template,
    request,
    session,
    stream_with_context,
    url_for,
)

from .config import Settings, parse_proxy_pool
from .db import SessionDB, parse_account_line
from .proxy_chain import ProxyChainManager
from .scheduler import BatchScheduler
from .sentinel import DEFAULT_SENTINEL_SV
from .session_fetcher import SessionFetcher, protocol_engine_available

_MAX_SSE_CLIENTS = 6
_SSE_MAX_SECONDS = 45.0


def create_app(
    settings: Settings,
    *,
    db: SessionDB | None = None,
    fetcher: SessionFetcher | None = None,
    proxy_chain: ProxyChainManager | None = None,
) -> Flask:
    app = Flask(
        __name__,
        template_folder=str(settings.project_root / "templates"),
        static_folder=str(settings.project_root / "static"),
    )
    app.secret_key = settings.get("FLASK_SECRET_KEY", "") or secrets.token_hex(32)

    store = db or SessionDB(settings.db_path)
    chain = proxy_chain or ProxyChainManager(settings.proxy_chain_path)
    try:
        chain.start_from_config()
    except Exception:
        pass
    scheduler = BatchScheduler(settings, store, fetcher=fetcher)
    sse_lock = threading.Lock()
    sse_active = {"count": 0}

    def _is_api_token_valid() -> bool:
        configured = settings.get("API_TOKEN", "").strip()
        if not configured:
            return False
        auth = str(request.headers.get("Authorization") or "").strip()
        token = auth[7:].strip() if auth.lower().startswith("bearer ") else str(request.headers.get("X-API-Key") or "").strip()
        return bool(token) and hmac.compare_digest(token, configured)

    @app.before_request
    def _auth_guard():
        path = request.path or "/"
        if path in {"/health", "/login", "/logout"} or path.startswith("/static/"):
            return None
        webui_pwd = settings.get("WEBUI_PASSWORD", "").strip()
        api_token = settings.get("API_TOKEN", "").strip()
        if path.startswith("/api/v1/"):
            if api_token:
                if _is_api_token_valid() or session.get("authenticated") is True:
                    return None
                return jsonify({"ok": False, "error": "Invalid or missing API token"}), 401
            if webui_pwd and session.get("authenticated") is not True:
                return jsonify({"ok": False, "error": "Authentication required"}), 401
            return None
        if not webui_pwd:
            return None
        if session.get("authenticated") is True or _is_api_token_valid():
            return None
        if path.startswith("/api/"):
            return jsonify({"ok": False, "error": "请先登录控制台"}), 401
        return redirect(url_for("login_view"))

    @app.after_request
    def _headers(resp: Response) -> Response:
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["X-Frame-Options"] = "DENY"
        resp.headers["Referrer-Policy"] = "no-referrer"
        return resp

    @app.get("/health")
    def health():
        engine, reason = protocol_engine_available()
        return jsonify(
            {
                "ok": True,
                "engine": engine or "",
                "engine_reason": reason,
                "browser_engine": engine or "",
                "browser_reason": reason,
            }
        )

    @app.route("/login", methods=["GET", "POST"])
    def login_view():
        webui_pwd = settings.get("WEBUI_PASSWORD", "").strip()
        if not webui_pwd:
            return redirect(url_for("index"))
        if request.method == "GET":
            return render_template("login.html", error="")
        submitted = str(request.form.get("password") or "")
        if submitted and hmac.compare_digest(submitted, webui_pwd):
            session["authenticated"] = True
            return redirect(url_for("index"))
        return render_template("login.html", error="密码错误"), 401

    @app.post("/logout")
    def logout_view():
        session.clear()
        return redirect(url_for("login_view"))

    @app.get("/")
    def index():
        return render_template("index.html", auth_enabled=bool(settings.get("WEBUI_PASSWORD", "").strip()))

    def _overview_dict() -> dict[str, Any]:
        engine, reason = protocol_engine_available()
        pool = settings.proxy_pool()
        return {
            "ok": True,
            "version": store.version,
            "counts": store.counts(),
            "batch": scheduler.overview(),
            "protocol": {"available": bool(engine), "engine": engine or "", "reason": reason},
            "browser": {"available": bool(engine), "engine": engine or "", "reason": reason},
            "proxies": scheduler.proxy_router.snapshot(pool),
            "proxy_chain": chain.status(),
        }

    @app.get("/api/overview")
    def api_overview():
        return jsonify(_overview_dict())

    @app.get("/api/events")
    def api_events():
        once = str(request.args.get("once") or "").strip().lower() in {"1", "true", "yes"}
        with sse_lock:
            if not once and sse_active["count"] >= _MAX_SSE_CLIENTS:
                return Response(
                    'retry: 5000\nevent: busy\ndata: {"ok":false}\n\n',
                    mimetype="text/event-stream",
                    headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
                )
            if not once:
                sse_active["count"] += 1

        def _gen():
            try:
                yield "retry: 3000\n\n"
                last_sig = ""
                started = time.monotonic()
                last_ping = started
                while True:
                    ov = _overview_dict()
                    sig = f"{ov['version']}|{ov['batch']['status']}|{ov['batch']['completed']}|{ov['batch']['total']}"
                    if sig != last_sig:
                        last_sig = sig
                        last_ping = time.monotonic()
                        yield f"event: status\ndata: {json.dumps(ov, ensure_ascii=False, separators=(',', ':'))}\n\n"
                    if once:
                        return
                    now = time.monotonic()
                    if (now - started) >= _SSE_MAX_SECONDS:
                        return
                    if (now - last_ping) >= 15.0:
                        last_ping = now
                        yield ": ping\n\n"
                    time.sleep(0.8)
            finally:
                if not once:
                    with sse_lock:
                        sse_active["count"] = max(0, sse_active["count"] - 1)

        return Response(
            stream_with_context(_gen()),
            mimetype="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.get("/api/accounts")
    def api_accounts():
        flt = str(request.args.get("filter") or "all")
        q = str(request.args.get("q") or "")
        rows = store.list_accounts(status_filter=flt, query=q, include_secrets=False)
        return jsonify({"ok": True, "counts": store.counts(), "accounts": rows})

    @app.post("/api/accounts/import")
    def api_accounts_import():
        data = request.get_json(silent=True) or {}
        text = str(data.get("text") or "")
        if not text.strip():
            return jsonify({"ok": False, "error": "请粘贴至少一行账号（email----password----2fa）"}), 400
        result = store.import_text(text)
        return jsonify({"ok": True, **result, "counts": store.counts()})

    @app.delete("/api/accounts/<account_id>")
    def api_account_delete(account_id: str):
        deleted = store.delete_accounts([account_id])
        return jsonify({"ok": True, "deleted": deleted, "counts": store.counts()})

    @app.post("/api/accounts/delete")
    def api_accounts_delete_many():
        data = request.get_json(silent=True) or {}
        ids = data.get("account_ids") if isinstance(data, dict) else []
        if not isinstance(ids, list) or not ids:
            return jsonify({"ok": False, "error": "请选择要删除的账号"}), 400
        deleted = store.delete_accounts([str(x) for x in ids])
        return jsonify({"ok": True, "deleted": deleted, "counts": store.counts()})

    @app.get("/api/accounts/<account_id>/session")
    def api_account_session(account_id: str):
        acc = store.get_account(account_id, include_secrets=True)
        if not acc:
            return jsonify({"ok": False, "error": "账号不存在"}), 404
        return jsonify(
            {
                "ok": True,
                "id": acc["id"],
                "email": acc["email"],
                "status": acc["status"],
                "plan_type": acc["plan_type"],
                "expires": acc["expires"],
                "fetched_at": acc["fetched_at"],
                "accessToken": acc["access_token"],
                "session_token": acc["session_token"],
                "session": acc["session"],
            }
        )

    @app.get("/api/accounts/<account_id>/logs")
    def api_account_logs(account_id: str):
        acc = store.get_account(account_id, include_secrets=False)
        if not acc:
            return jsonify({"ok": False, "error": "账号不存在"}), 404
        return jsonify({"ok": True, "email": acc["email"], "logs": store.get_logs(account_id)})

    @app.post("/api/batch/start")
    def api_batch_start():
        data = request.get_json(silent=True) or {}
        mode = str(data.get("mode") or "login").strip().lower()
        scope = str(data.get("scope") or "pending").strip().lower()
        ids = data.get("account_ids") if isinstance(data.get("account_ids"), list) else []
        if not ids:
            rows = store.list_accounts(status_filter=scope, include_secrets=False)
            if mode == "refresh":
                ids = [r["id"] for r in rows if r.get("has_cookie")]
            else:
                ids = [r["id"] for r in rows]
        try:
            batch = scheduler.start_batch(
                [str(x) for x in ids],
                mode=mode,
                concurrency=data.get("concurrency"),
                retry_limit=data.get("retry_limit"),
            )
        except (ValueError, RuntimeError) as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        return jsonify({"ok": True, "batch": batch})

    @app.post("/api/batch/stop")
    def api_batch_stop():
        return jsonify({"ok": True, "batch": scheduler.stop_batch()})

    @app.post("/api/export")
    def api_export():
        data = request.get_json(silent=True) or {}
        fmt = str(data.get("format") or "json").strip().lower()
        ids = data.get("account_ids") if isinstance(data.get("account_ids"), list) else []
        rows = store.list_accounts(status_filter="success", include_secrets=True)
        if ids:
            want = {str(x) for x in ids}
            rows = [r for r in rows if r["id"] in want]
        rows = [r for r in rows if r.get("access_token") or r.get("session")]
        if fmt == "access_token":
            lines = [f"{r['email']}----{r['access_token']}" for r in rows if r.get("access_token")]
            return Response(
                "\n".join(lines) + ("\n" if lines else ""),
                mimetype="text/plain; charset=utf-8",
                headers={"Content-Disposition": "attachment; filename=chatgpt-access-tokens.txt"},
            )
        if fmt == "session_token":
            lines = [f"{r['email']}----{r['session_token']}" for r in rows if r.get("session_token")]
            return Response(
                "\n".join(lines) + ("\n" if lines else ""),
                mimetype="text/plain; charset=utf-8",
                headers={"Content-Disposition": "attachment; filename=chatgpt-session-cookies.txt"},
            )
        exported = [
            {
                "email": r["email"],
                "plan_type": r["plan_type"],
                "expires": r["expires"],
                "fetched_at": r["fetched_at"],
                "accessToken": r["access_token"],
                "session_token": r["session_token"],
                "session": r["session"],
            }
            for r in rows
        ]
        return Response(
            json.dumps(exported, ensure_ascii=False, indent=2) + "\n",
            mimetype="application/json; charset=utf-8",
            headers={"Content-Disposition": "attachment; filename=chatgpt-web-sessions.json"},
        )

    @app.get("/api/settings")
    def api_get_settings():
        return jsonify(
            {
                "ok": True,
                "settings": {
                    "browser_locale": settings.get("BROWSER_LOCALE", ""),
                    "fingerprint_ua": settings.get("FINGERPRINT_UA", ""),
                    "sentinel_sv": settings.get("SENTINEL_SV", DEFAULT_SENTINEL_SV),
                    "sentinel_max_pow_attempts": settings.get_int(
                        "SENTINEL_MAX_POW_ATTEMPTS", 500_000, minimum=1_000, maximum=5_000_000
                    ),
                    "max_concurrency": settings.get_int("MAX_CONCURRENCY", 5, minimum=1, maximum=20),
                    "default_retry_limit": settings.get_int("DEFAULT_RETRY_LIMIT", 2, minimum=0, maximum=5),
                    "request_timeout": settings.get_int("REQUEST_TIMEOUT", 30, minimum=10, maximum=180),
                    "proxy_pool": "\n".join(settings.proxy_pool()),
                    "api_token_configured": bool(settings.get("API_TOKEN", "").strip()),
                },
            }
        )

    @app.post("/api/settings")
    def api_save_settings():
        data = request.get_json(silent=True) or {}
        updates: dict[str, str] = {}
        if "browser_locale" in data:
            locale = str(data.get("browser_locale") or "").strip().lower()
            updates["BROWSER_LOCALE"] = locale if locale.isalpha() and len(locale) <= 8 else ""
        if "fingerprint_ua" in data:
            updates["FINGERPRINT_UA"] = str(data.get("fingerprint_ua") or "").strip()
        if "sentinel_sv" in data:
            sv = str(data.get("sentinel_sv") or "").strip()
            updates["SENTINEL_SV"] = sv if sv.isalnum() else DEFAULT_SENTINEL_SV
        if "sentinel_max_pow_attempts" in data:
            try:
                pow_attempts = int(data["sentinel_max_pow_attempts"])
            except (TypeError, ValueError):
                pow_attempts = 500_000
            updates["SENTINEL_MAX_POW_ATTEMPTS"] = str(max(1_000, min(5_000_000, pow_attempts)))
        if "max_concurrency" in data:
            updates["MAX_CONCURRENCY"] = str(max(1, min(20, int(data["max_concurrency"] or 5))))
        if "default_retry_limit" in data:
            updates["DEFAULT_RETRY_LIMIT"] = str(max(0, min(5, int(data["default_retry_limit"] or 2))))
        if "request_timeout" in data:
            updates["REQUEST_TIMEOUT"] = str(max(10, min(180, int(data["request_timeout"] or 30))))
        if "proxy_pool" in data:
            parsed = parse_proxy_pool(data.get("proxy_pool"))
            updates["PROXY_POOL"] = json.dumps(parsed, ensure_ascii=False)
        if str(data.get("api_token") or "").strip():
            updates["API_TOKEN"] = str(data["api_token"]).strip()
        if updates:
            settings.update_env(updates)
        return jsonify({"ok": True, "proxy_count": len(settings.proxy_pool())})

    @app.get("/api/proxy-chain")
    def api_get_proxy_chain():
        return jsonify({"ok": True, "chain": chain.status()})

    @app.post("/api/proxy-chain")
    def api_save_proxy_chain():
        data = request.get_json(silent=True) or {}
        try:
            state = chain.configure(
                enabled=bool(data.get("enabled", True)),
                first_hop=str(data.get("first_hop") or ""),
                base_port=data.get("base_port", 31200),
                upstreams=data.get("upstreams", ""),
            )
        except ValueError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        if state.get("running") and bool(data.get("apply_to_pool", True)) and state.get("local_proxies"):
            settings.update_env({"PROXY_POOL": json.dumps(state["local_proxies"], ensure_ascii=False)})
        return jsonify({"ok": True, "chain": state})

    # ---------------- Programmatic REST API (/api/v1/*) ----------------

    @app.post("/api/v1/fetch")
    def api_v1_fetch():
        data = request.get_json(silent=True) or {}
        email = str(data.get("email") or "").strip()
        password = str(data.get("password") or "").strip()
        totp_secret = str(data.get("totp_secret") or data.get("totp") or "").strip()
        line = str(data.get("line") or "").strip()
        if line and not (email and password and totp_secret):
            try:
                parsed = parse_account_line(line)
            except ValueError as exc:
                return jsonify({"ok": False, "error": str(exc)}), 400
            if not parsed:
                return jsonify({"ok": False, "error": "line 格式应为 email----password----2fa"}), 400
            email, password, totp_secret = parsed
        if not (email and password and totp_secret):
            return jsonify({"ok": False, "error": "缺少 email / password / totp_secret"}), 400
        try:
            acc = store.upsert_single(email, password, totp_secret)
        except ValueError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400

        retry_limit = max(0, min(3, int(data.get("retry_limit", 1))))
        res = scheduler.fetch_one_sync(acc["id"], mode="login", retry_limit=retry_limit)
        out_acc = res.get("account") or {}
        if not res.get("ok"):
            return (
                jsonify(
                    {
                        "ok": False,
                        "email": email,
                        "error": out_acc.get("message") or "获取网页 Session 失败",
                    }
                ),
                502,
            )
        return jsonify(
            {
                "ok": True,
                "email": out_acc["email"],
                "plan_type": out_acc["plan_type"],
                "expires": out_acc["expires"],
                "accessToken": out_acc["access_token"],
                "session_token": out_acc["session_token"],
                "session": out_acc["session"],
            }
        )

    @app.post("/api/v1/refresh")
    def api_v1_refresh():
        data = request.get_json(silent=True) or {}
        email = str(data.get("email") or "").strip()
        direct_cookie = str(data.get("session_token") or "").strip()
        if email:
            acc = store.get_by_email(email, include_secrets=True)
            if not acc:
                return jsonify({"ok": False, "error": "账号不存在"}), 404
            if not acc.get("session_token"):
                return jsonify({"ok": False, "error": "该账号尚未保存 session_token Cookie"}), 400
            res = scheduler.fetch_one_sync(acc["id"], mode="refresh", retry_limit=1)
            out_acc = res.get("account") or {}
            if not res.get("ok"):
                return jsonify({"ok": False, "error": out_acc.get("message") or "刷新失败"}), 502
            return jsonify(
                {
                    "ok": True,
                    "email": out_acc["email"],
                    "accessToken": out_acc["access_token"],
                    "session_token": out_acc["session_token"],
                    "expires": out_acc["expires"],
                    "session": out_acc["session"],
                }
            )
        if direct_cookie:
            pool = settings.proxy_pool()
            proxy = scheduler.proxy_router.pick(pool) if pool else ""
            try:
                f = scheduler._make_fetcher()
                r = f.refresh_with_cookie(direct_cookie, proxy=proxy)
            except Exception as exc:
                return jsonify({"ok": False, "error": str(exc)}), 502
            return jsonify(
                {
                    "ok": True,
                    "accessToken": r.session.get("accessToken", ""),
                    "session_token": r.session_token,
                    "expires": r.session.get("expires", ""),
                    "session": r.session,
                }
            )
        return jsonify({"ok": False, "error": "请提供 email 或 session_token"}), 400

    @app.get("/api/v1/session/<email>")
    def api_v1_get_session(email: str):
        acc = store.get_by_email(email, include_secrets=True)
        if not acc or not (acc.get("access_token") or acc.get("session")):
            return jsonify({"ok": False, "error": "未找到该账号的已保存 Session"}), 404
        return jsonify(
            {
                "ok": True,
                "email": acc["email"],
                "plan_type": acc["plan_type"],
                "expires": acc["expires"],
                "fetched_at": acc["fetched_at"],
                "accessToken": acc["access_token"],
                "session_token": acc["session_token"],
                "session": acc["session"],
            }
        )

    return app
