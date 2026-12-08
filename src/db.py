"""SQLite (WAL) single-source-of-truth store for accounts, web sessions, and logs."""
from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .totp import normalize_totp_secret


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def account_id_for_email(email: str) -> str:
    return hashlib.sha256(email.strip().casefold().encode("utf-8")).hexdigest()[:24]


def parse_account_line(raw: str) -> tuple[str, str, str] | None:
    """Parse `email----password----totp` (supports ---- / ==== / |)."""
    line = str(raw or "").strip()
    if not line or line.startswith("#"):
        return None
    for sep in ("----", "====", "|"):
        first = line.find(sep)
        last = line.rfind(sep)
        if first > 0 and last > first:
            email = line[:first].strip()
            password = line[first + len(sep) : last].strip()
            totp_raw = line[last + len(sep) :].strip()
            if "@" in email and password and totp_raw:
                totp = normalize_totp_secret(totp_raw)
                return email, password, totp
    return None


class SessionDB:
    """Thread-safe WAL-mode SQLite store."""

    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self._local = threading.local()
        self._init_lock = threading.RLock()
        self._initialized = False
        self._version = 0

    @property
    def version(self) -> int:
        return self._version

    def _bump(self) -> None:
        self._version += 1

    def _connect(self) -> sqlite3.Connection:
        conn: sqlite3.Connection | None = getattr(self._local, "conn", None)
        if conn is not None:
            return conn
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=15.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=5000")
        self._local.conn = conn
        if not self._initialized:
            with self._init_lock:
                if not self._initialized:
                    self._init_schema(conn)
                    self._initialized = True
        return conn

    def _init_schema(self, conn: sqlite3.Connection) -> None:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS accounts (
                id TEXT PRIMARY KEY,
                email TEXT NOT NULL UNIQUE,
                password TEXT NOT NULL,
                totp_secret TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                stage TEXT NOT NULL DEFAULT '',
                message TEXT NOT NULL DEFAULT '',
                driver_used TEXT NOT NULL DEFAULT '',
                access_token TEXT NOT NULL DEFAULT '',
                session_token TEXT NOT NULL DEFAULT '',
                session_json TEXT NOT NULL DEFAULT '',
                expires TEXT NOT NULL DEFAULT '',
                plan_type TEXT NOT NULL DEFAULT '',
                chatgpt_account_id TEXT NOT NULL DEFAULT '',
                fetched_at TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_accounts_status ON accounts(status);
            CREATE INDEX IF NOT EXISTS idx_accounts_updated ON accounts(updated_at DESC);

            CREATE TABLE IF NOT EXISTS account_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                account_id TEXT NOT NULL,
                level TEXT NOT NULL DEFAULT 'INFO',
                message TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_logs_account ON account_logs(account_id, id DESC);
            """
        )

    def import_text(self, text: str) -> dict[str, Any]:
        parsed: list[tuple[str, str, str]] = []
        invalid_lines: list[int] = []
        for lineno, raw in enumerate(str(text or "").splitlines(), start=1):
            stripped = raw.strip()
            if not stripped or stripped.startswith("#"):
                continue
            try:
                item = parse_account_line(stripped)
            except ValueError:
                item = None
            if item is None:
                if len(invalid_lines) < 30:
                    invalid_lines.append(lineno)
            else:
                parsed.append(item)

        inserted = 0
        updated = 0
        now = utc_now()
        conn = self._connect()
        conn.execute("BEGIN IMMEDIATE")
        try:
            for email, password, totp_secret in parsed:
                aid = account_id_for_email(email)
                existing = conn.execute("SELECT id FROM accounts WHERE id = ?", (aid,)).fetchone()
                if existing:
                    conn.execute(
                        """
                        UPDATE accounts
                           SET email = ?, password = ?, totp_secret = ?, updated_at = ?
                         WHERE id = ?
                        """,
                        (email, password, totp_secret, now, aid),
                    )
                    updated += 1
                else:
                    conn.execute(
                        """
                        INSERT INTO accounts
                            (id, email, password, totp_secret, status, created_at, updated_at)
                        VALUES (?, ?, ?, ?, 'pending', ?, ?)
                        """,
                        (aid, email, password, totp_secret, now, now),
                    )
                    inserted += 1
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        if inserted or updated:
            self._bump()
        return {
            "parsed": len(parsed),
            "inserted": inserted,
            "updated": updated,
            "invalid": len(invalid_lines),
            "invalid_lines": invalid_lines,
        }

    def upsert_single(self, email: str, password: str, totp_secret: str) -> dict[str, Any]:
        normalized_totp = normalize_totp_secret(totp_secret)
        aid = account_id_for_email(email)
        now = utc_now()
        conn = self._connect()
        conn.execute("BEGIN IMMEDIATE")
        try:
            existing = conn.execute("SELECT id FROM accounts WHERE id = ?", (aid,)).fetchone()
            if existing:
                conn.execute(
                    "UPDATE accounts SET email=?, password=?, totp_secret=?, updated_at=? WHERE id=?",
                    (email.strip(), password.strip(), normalized_totp, now, aid),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO accounts (id, email, password, totp_secret, status, created_at, updated_at)
                    VALUES (?, ?, ?, ?, 'pending', ?, ?)
                    """,
                    (aid, email.strip(), password.strip(), normalized_totp, now, now),
                )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        self._bump()
        return self.get_account(aid, include_secrets=True) or {}

    @staticmethod
    def _row_to_dict(row: sqlite3.Row, *, include_secrets: bool = False) -> dict[str, Any]:
        d = dict(row)
        has_session = bool(d.get("access_token") or d.get("session_json"))
        public: dict[str, Any] = {
            "id": d["id"],
            "email": d["email"],
            "status": d["status"],
            "stage": d["stage"],
            "message": d["message"],
            "driver_used": d["driver_used"],
            "has_session": has_session,
            "has_cookie": bool(d.get("session_token")),
            "expires": d["expires"],
            "plan_type": d["plan_type"],
            "chatgpt_account_id": d["chatgpt_account_id"],
            "fetched_at": d["fetched_at"],
            "created_at": d["created_at"],
            "updated_at": d["updated_at"],
        }
        if include_secrets:
            public["password"] = d["password"]
            public["totp_secret"] = d["totp_secret"]
            public["access_token"] = d["access_token"]
            public["session_token"] = d["session_token"]
            try:
                public["session"] = json.loads(d["session_json"]) if d["session_json"] else None
            except Exception:
                public["session"] = None
        return public

    def list_accounts(
        self,
        *,
        status_filter: str = "all",
        query: str = "",
        include_secrets: bool = False,
    ) -> list[dict[str, Any]]:
        conn = self._connect()
        clauses: list[str] = []
        params: list[Any] = []
        flt = str(status_filter or "all").strip().lower()
        if flt == "success":
            clauses.append("(status = 'success' OR access_token != '')")
        elif flt == "failed":
            clauses.append("status = 'failed' AND access_token = ''")
        elif flt == "pending":
            clauses.append("status IN ('pending', 'queued', 'running', 'retry_wait') AND access_token = ''")
        elif flt == "active":
            clauses.append("status IN ('queued', 'running', 'retry_wait')")
        q = str(query or "").strip().lower()
        if q:
            clauses.append("(LOWER(email) LIKE ? OR LOWER(message) LIKE ? OR LOWER(plan_type) LIKE ?)")
            like = f"%{q}%"
            params.extend([like, like, like])
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = conn.execute(
            f"SELECT * FROM accounts {where} ORDER BY updated_at DESC, created_at DESC",
            params,
        ).fetchall()
        return [self._row_to_dict(r, include_secrets=include_secrets) for r in rows]

    def counts(self) -> dict[str, int]:
        conn = self._connect()
        rows = conn.execute("SELECT status, access_token FROM accounts").fetchall()
        total = len(rows)
        success = sum(1 for r in rows if r["status"] == "success" or bool(r["access_token"]))
        active = sum(1 for r in rows if r["status"] in {"queued", "running", "retry_wait"})
        failed = sum(1 for r in rows if r["status"] == "failed" and not r["access_token"])
        pending = max(0, total - success - failed - active)
        return {
            "total": total,
            "success": success,
            "failed": failed,
            "active": active,
            "pending": pending,
        }

    def get_account(self, account_id: str, *, include_secrets: bool = False) -> dict[str, Any] | None:
        conn = self._connect()
        row = conn.execute("SELECT * FROM accounts WHERE id = ?", (str(account_id),)).fetchone()
        return self._row_to_dict(row, include_secrets=include_secrets) if row else None

    def get_by_email(self, email: str, *, include_secrets: bool = False) -> dict[str, Any] | None:
        return self.get_account(account_id_for_email(email), include_secrets=include_secrets)

    def update_status(
        self,
        account_id: str,
        *,
        status: str,
        stage: str = "",
        message: str = "",
        driver_used: str | None = None,
    ) -> None:
        conn = self._connect()
        now = utc_now()
        conn.execute("BEGIN IMMEDIATE")
        try:
            if driver_used is not None:
                conn.execute(
                    "UPDATE accounts SET status=?, stage=?, message=?, driver_used=?, updated_at=? WHERE id=?",
                    (status, stage, message[:500], driver_used, now, str(account_id)),
                )
            else:
                conn.execute(
                    "UPDATE accounts SET status=?, stage=?, message=?, updated_at=? WHERE id=?",
                    (status, stage, message[:500], now, str(account_id)),
                )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        self._bump()

    def save_session(
        self,
        account_id: str,
        *,
        session_payload: dict[str, Any],
        session_token: str = "",
        driver_used: str = "protocol",
        message: str = "已获取网页 Session",
    ) -> None:
        access_token = str(session_payload.get("accessToken") or "").strip()
        expires = str(session_payload.get("expires") or "").strip()
        account_obj = session_payload.get("account") if isinstance(session_payload.get("account"), dict) else {}
        plan_type = str(
            account_obj.get("planType")
            or account_obj.get("plan_type")
            or session_payload.get("planType")
            or ""
        ).strip()
        chatgpt_account_id = str(
            account_obj.get("id")
            or session_payload.get("account_id")
            or (session_payload.get("user") or {}).get("id")
            or ""
        ).strip()
        serialized = json.dumps(session_payload, ensure_ascii=False, separators=(",", ":"))
        now = utc_now()
        conn = self._connect()
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute(
                """
                UPDATE accounts
                   SET status = 'success',
                       stage = '已完成',
                       message = ?,
                       driver_used = ?,
                       access_token = ?,
                       session_token = CASE WHEN ? != '' THEN ? ELSE session_token END,
                       session_json = ?,
                       expires = ?,
                       plan_type = ?,
                       chatgpt_account_id = ?,
                       fetched_at = ?,
                       updated_at = ?
                 WHERE id = ?
                """,
                (
                    message[:500],
                    driver_used,
                    access_token,
                    session_token,
                    session_token,
                    serialized,
                    expires,
                    plan_type,
                    chatgpt_account_id,
                    now,
                    now,
                    str(account_id),
                ),
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        self._bump()

    def delete_accounts(self, account_ids: list[str]) -> int:
        ids = [str(x).strip() for x in account_ids if str(x).strip()]
        if not ids:
            return 0
        conn = self._connect()
        conn.execute("BEGIN IMMEDIATE")
        try:
            placeholders = ",".join("?" for _ in ids)
            cur = conn.execute(f"DELETE FROM accounts WHERE id IN ({placeholders})", ids)
            conn.execute(f"DELETE FROM account_logs WHERE account_id IN ({placeholders})", ids)
            conn.execute("COMMIT")
            deleted = cur.rowcount
        except Exception:
            conn.execute("ROLLBACK")
            raise
        if deleted:
            self._bump()
        return deleted

    def append_log(self, account_id: str, message: str, *, level: str = "INFO") -> None:
        conn = self._connect()
        now = utc_now()
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute(
                "INSERT INTO account_logs (account_id, level, message, created_at) VALUES (?, ?, ?, ?)",
                (str(account_id), str(level or "INFO").upper(), str(message)[:1000], now),
            )
            # Keep last 200 log lines per account
            conn.execute(
                """
                DELETE FROM account_logs
                 WHERE account_id = ?
                   AND id NOT IN (
                       SELECT id FROM account_logs WHERE account_id = ? ORDER BY id DESC LIMIT 200
                   )
                """,
                (str(account_id), str(account_id)),
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise

    def get_logs(self, account_id: str, *, limit: int = 120) -> list[dict[str, Any]]:
        conn = self._connect()
        rows = conn.execute(
            "SELECT id, level, message, created_at FROM account_logs WHERE account_id = ? ORDER BY id DESC LIMIT ?",
            (str(account_id), max(1, min(500, int(limit)))),
        ).fetchall()
        return [dict(r) for r in reversed(rows)]
