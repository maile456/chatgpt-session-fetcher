from __future__ import annotations

import time
from pathlib import Path

import pytest

from src.config import Settings, parse_proxy_pool
from src.db import SessionDB, parse_account_line
from src.proxy_chain import ProxyChainManager, _is_hop_in_cooldown, _is_http_200, _mark_hop_failed, _mark_hop_ok
from src.proxy_router import ProxyHealthRouter
from src.session_fetcher import FetchError, FetchResult
from src.totp import current_totp, normalize_totp_secret
from src.webapp import create_app


class _FakeFetcher:
    def __init__(self, *, fail_once: bool = False):
        self.fail_once = fail_once
        self.calls: list[dict] = []

    def login_password_totp(self, *, email, password, totp_secret, proxy="", **kwargs):
        self.calls.append({"kind": "login", "email": email, "proxy": proxy})
        if self.fail_once and len(self.calls) == 1:
            raise FetchError("transient proxy timeout", code="proxy_error", retryable=True)
        return FetchResult(
            session={
                "accessToken": f"at_{email}",
                "expires": "2099-01-01T00:00:00.000Z",
                "account": {"id": "acc_123", "planType": "plus"},
                "user": {"email": email},
            },
            session_token=f"cookie_{email}",
            driver="protocol",
        )

    def refresh_with_cookie(self, session_token, *, proxy="", **kwargs):
        self.calls.append({"kind": "refresh", "session_token": session_token, "proxy": proxy})
        return FetchResult(
            session={
                "accessToken": "at_refreshed",
                "expires": "2099-02-01T00:00:00.000Z",
                "account": {"id": "acc_123", "planType": "plus"},
            },
            session_token="cookie_refreshed",
            driver="cookie_refresh",
        )


def _make_app(tmp_path: Path, *, fetcher=None, env_text: str = ""):
    if env_text:
        (tmp_path / ".env").write_text(env_text, encoding="utf-8")
    settings = Settings(
        project_root=tmp_path,
        data_dir=tmp_path / "data",
        log_dir=tmp_path / "logs",
    )
    app = create_app(settings, fetcher=fetcher or _FakeFetcher())
    app.config["TESTING"] = True
    return app, app.test_client(), settings


def test_totp_normalization_and_generation():
    assert normalize_totp_secret("jbsw y3dp-ehpk3pxp") == "JBSWY3DPEHPK3PXP"
    assert normalize_totp_secret("otpauth://totp/OpenAI:a@b.com?secret=JBSWY3DPEHPK3PXP&issuer=OpenAI") == "JBSWY3DPEHPK3PXP"
    code = current_totp("JBSWY3DPEHPK3PXP")
    assert len(code) == 6 and code.isdigit()
    with pytest.raises(ValueError):
        normalize_totp_secret("not-valid-base32!!!")


def test_parse_account_lines_and_proxy_pool():
    assert parse_account_line("a@b.com----pass123----JBSWY3DPEHPK3PXP") == ("a@b.com", "pass123", "JBSWY3DPEHPK3PXP")
    assert parse_account_line("a@b.com|p==1|JBSWY3DPEHPK3PXP") == ("a@b.com", "p==1", "JBSWY3DPEHPK3PXP")
    assert parse_account_line("a@b.com====pass====JBSWY3DPEHPK3PXP") == ("a@b.com", "pass", "JBSWY3DPEHPK3PXP")
    assert parse_account_line("# comment") is None

    escaped = r'"[\"http://127.0.0.1:31200\", \"http://127.0.0.1:31201\"]"'
    assert parse_proxy_pool(escaped) == ["http://127.0.0.1:31200", "http://127.0.0.1:31201"]


def test_sqlite_wal_import_save_and_logs(tmp_path: Path):
    db = SessionDB(tmp_path / "data" / "state.db")
    res = db.import_text(
        "alice@example.com----p1----JBSWY3DPEHPK3PXP\n"
        "bad-line\n"
        "bob@example.com|p2|JBSWY3DPEHPK3PXP\n"
    )
    assert res["inserted"] == 2
    assert res["invalid"] == 1
    assert db.counts()["total"] == 2

    alice = db.get_by_email("alice@example.com", include_secrets=True)
    assert alice is not None
    db.save_session(
        alice["id"],
        session_payload={"accessToken": "tok1", "expires": "2099-01-01", "account": {"planType": "plus"}},
        session_token="ck1",
        driver_used="protocol",
    )
    db.append_log(alice["id"], "hello log")
    assert db.counts()["success"] == 1
    assert len(db.get_logs(alice["id"])) == 1
    assert db.delete_accounts([alice["id"]]) == 1
    assert db.counts()["total"] == 1


def test_rest_api_fetch_refresh_and_auth(tmp_path: Path):
    _, client, _ = _make_app(tmp_path, env_text="API_TOKEN=secret-tok\n")

    # Unauthorized without Bearer token
    r_unauth = client.post("/api/v1/fetch", json={"line": "alice@example.com----p1----JBSWY3DPEHPK3PXP"})
    assert r_unauth.status_code == 401

    headers = {"Authorization": "Bearer secret-tok"}
    r_fetch = client.post(
        "/api/v1/fetch",
        headers=headers,
        json={"line": "alice@example.com----p1----JBSWY3DPEHPK3PXP"},
    )
    assert r_fetch.status_code == 200
    body = r_fetch.get_json()
    assert body["ok"] is True
    assert body["accessToken"] == "at_alice@example.com"
    assert body["session_token"] == "cookie_alice@example.com"
    assert body["plan_type"] == "plus"

    r_get = client.get("/api/v1/session/alice@example.com", headers=headers)
    assert r_get.status_code == 200
    assert r_get.get_json()["accessToken"] == "at_alice@example.com"

    r_ref = client.post("/api/v1/refresh", headers=headers, json={"email": "alice@example.com"})
    assert r_ref.status_code == 200
    assert r_ref.get_json()["accessToken"] == "at_refreshed"


def test_webui_batch_sse_and_export(tmp_path: Path):
    fetcher = _FakeFetcher()
    _, client, _ = _make_app(tmp_path, fetcher=fetcher)

    imp = client.post(
        "/api/accounts/import",
        json={"text": "u1@example.com----p1----JBSWY3DPEHPK3PXP\nu2@example.com----p2----JBSWY3DPEHPK3PXP"},
    )
    assert imp.status_code == 200
    assert imp.get_json()["inserted"] == 2

    start = client.post("/api/batch/start", json={"scope": "pending", "mode": "login", "concurrency": 2})
    assert start.status_code == 200

    # Wait briefly for fake fetcher batch to finish
    for _ in range(40):
        ov = client.get("/api/overview").get_json()
        if not ov["batch"]["active"]:
            break
        time.sleep(0.05)
    assert ov["counts"]["success"] == 2

    sse = client.get("/api/events?once=1")
    assert sse.status_code == 200
    assert sse.mimetype == "text/event-stream"
    assert "event: status" in sse.get_data(as_text=True)

    exp_json = client.post("/api/export", json={"format": "json"})
    assert exp_json.status_code == 200
    assert "at_u1@example.com" in exp_json.get_data(as_text=True)

    exp_txt = client.post("/api/export", json={"format": "access_token"})
    assert exp_txt.status_code == 200
    assert "u1@example.com----at_u1@example.com" in exp_txt.get_data(as_text=True)


def test_proxy_router_and_chain_helpers(tmp_path: Path):
    now = [100.0]
    router = ProxyHealthRouter(clock=lambda: now[0])
    pool = ["http://127.0.0.1:31200", "http://127.0.0.1:31201"]
    p1 = router.pick(pool)
    router.record_failure(p1, "timeout")
    assert router.pick(pool) != p1

    assert _is_http_200("HTTP/1.1 200 Connection Established") is True
    assert _is_http_200("HTTP/1.1 502 Bad Gateway 200") is False
    hop = ("127.0.0.1", 29998, "")
    _mark_hop_failed(hop)
    assert _is_hop_in_cooldown(hop) is True
    _mark_hop_ok(hop)
    assert _is_hop_in_cooldown(hop) is False

    mgr = ProxyChainManager(tmp_path / "proxy-chain.json")
    with pytest.raises(ValueError):
        mgr.configure(enabled=True, base_port=65001, upstreams=["http://u:p@h:1000"])

