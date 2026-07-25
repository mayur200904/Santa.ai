"""Durable state for the Gmail intake platform plugin."""

from __future__ import annotations

import json
import sqlite3
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from hermes_constants import get_hermes_home


DEFAULT_DB_FILENAME = "gmail_intake.db"


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def resolve_store_path(path: str | Path | None = None) -> Path:
    if path:
        return Path(path)
    return get_hermes_home() / DEFAULT_DB_FILENAME


@dataclass(frozen=True)
class MailboxRecord:
    account_id: str
    email: str
    token_path: str
    profile: str = "default"
    labels: tuple[str, ...] = ("INBOX",)
    routing_rules: str = ""
    notify_telegram: bool = True
    telegram_chat_id: str = ""
    watch_history_id: str = ""
    watch_expiration_ms: int | None = None


class GmailIntakeStore:
    """SQLite-backed state store for mailbox watches and processed messages."""

    def __init__(self, path: str | Path | None = None):
        self.path = resolve_store_path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        return conn

    def _init_db(self) -> None:
        with self._lock, self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS mailboxes (
                    account_id TEXT PRIMARY KEY,
                    email TEXT NOT NULL UNIQUE,
                    token_path TEXT NOT NULL,
                    profile TEXT NOT NULL DEFAULT 'default',
                    labels_json TEXT NOT NULL DEFAULT '["INBOX"]',
                    routing_rules TEXT NOT NULL DEFAULT '',
                    notify_telegram INTEGER NOT NULL DEFAULT 1,
                    telegram_chat_id TEXT NOT NULL DEFAULT '',
                    watch_history_id TEXT NOT NULL DEFAULT '',
                    watch_expiration_ms INTEGER,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS pubsub_events (
                    event_id TEXT PRIMARY KEY,
                    account_id TEXT,
                    email TEXT,
                    history_id TEXT,
                    payload_json TEXT NOT NULL,
                    received_at TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'queued',
                    error TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS processed_messages (
                    account_id TEXT NOT NULL,
                    message_id TEXT NOT NULL,
                    thread_id TEXT NOT NULL DEFAULT '',
                    history_id TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL,
                    draft_id TEXT NOT NULL DEFAULT '',
                    error TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (account_id, message_id)
                );

                CREATE TABLE IF NOT EXISTS draft_actions (
                    draft_id TEXT PRIMARY KEY,
                    account_id TEXT NOT NULL,
                    message_id TEXT NOT NULL,
                    thread_id TEXT NOT NULL DEFAULT '',
                    sender TEXT NOT NULL DEFAULT '',
                    subject TEXT NOT NULL DEFAULT '',
                    preview TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL
                );
                """
            )

    @staticmethod
    def _row_to_mailbox(row: sqlite3.Row) -> MailboxRecord:
        try:
            labels = tuple(json.loads(row["labels_json"] or "[]") or ("INBOX",))
        except Exception:
            labels = ("INBOX",)
        return MailboxRecord(
            account_id=row["account_id"],
            email=row["email"],
            token_path=row["token_path"],
            profile=row["profile"] or "default",
            labels=labels,
            routing_rules=row["routing_rules"] or "",
            notify_telegram=bool(row["notify_telegram"]),
            telegram_chat_id=row["telegram_chat_id"] or "",
            watch_history_id=row["watch_history_id"] or "",
            watch_expiration_ms=row["watch_expiration_ms"],
        )

    def upsert_mailbox(self, record: MailboxRecord) -> MailboxRecord:
        now = utc_now_iso()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO mailboxes (
                    account_id, email, token_path, profile, labels_json,
                    routing_rules, notify_telegram, telegram_chat_id,
                    watch_history_id, watch_expiration_ms, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(account_id) DO UPDATE SET
                    email=excluded.email,
                    token_path=excluded.token_path,
                    profile=excluded.profile,
                    labels_json=excluded.labels_json,
                    routing_rules=excluded.routing_rules,
                    notify_telegram=excluded.notify_telegram,
                    telegram_chat_id=excluded.telegram_chat_id,
                    updated_at=excluded.updated_at
                """,
                (
                    record.account_id,
                    record.email,
                    record.token_path,
                    record.profile,
                    json.dumps(list(record.labels)),
                    record.routing_rules,
                    1 if record.notify_telegram else 0,
                    record.telegram_chat_id,
                    record.watch_history_id,
                    record.watch_expiration_ms,
                    now,
                    now,
                ),
            )
        return self.get_mailbox(record.account_id) or record

    def get_mailbox(self, account_id: str) -> MailboxRecord | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM mailboxes WHERE account_id = ?",
                (account_id,),
            ).fetchone()
        return self._row_to_mailbox(row) if row else None

    def get_mailbox_by_email(self, email: str) -> MailboxRecord | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM mailboxes WHERE lower(email) = lower(?)",
                (email,),
            ).fetchone()
        return self._row_to_mailbox(row) if row else None

    def list_mailboxes(self) -> list[MailboxRecord]:
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT * FROM mailboxes ORDER BY email").fetchall()
        return [self._row_to_mailbox(row) for row in rows]

    def update_watch(
        self,
        account_id: str,
        *,
        history_id: str,
        expiration_ms: int | None,
    ) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                UPDATE mailboxes
                SET watch_history_id = ?, watch_expiration_ms = ?, updated_at = ?
                WHERE account_id = ?
                """,
                (str(history_id or ""), expiration_ms, utc_now_iso(), account_id),
            )

    def record_pubsub_event(
        self,
        event_id: str,
        *,
        payload: dict[str, Any],
        account_id: str = "",
        email: str = "",
        history_id: str = "",
    ) -> bool:
        with self._lock, self._connect() as conn:
            try:
                conn.execute(
                    """
                    INSERT INTO pubsub_events (
                        event_id, account_id, email, history_id, payload_json,
                        received_at
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        event_id,
                        account_id,
                        email,
                        str(history_id or ""),
                        json.dumps(payload, sort_keys=True),
                        utc_now_iso(),
                    ),
                )
                return True
            except sqlite3.IntegrityError:
                return False

    def mark_pubsub_event(self, event_id: str, status: str, error: str = "") -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE pubsub_events SET status = ?, error = ? WHERE event_id = ?",
                (status, error[:1000], event_id),
            )

    def has_processed_message(self, account_id: str, message_id: str) -> bool:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                """
                SELECT 1 FROM processed_messages
                WHERE account_id = ? AND message_id = ?
                """,
                (account_id, message_id),
            ).fetchone()
        return row is not None

    def record_processed_message(
        self,
        account_id: str,
        message_id: str,
        *,
        thread_id: str = "",
        history_id: str = "",
        status: str,
        draft_id: str = "",
        error: str = "",
    ) -> None:
        now = utc_now_iso()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO processed_messages (
                    account_id, message_id, thread_id, history_id, status,
                    draft_id, error, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(account_id, message_id) DO UPDATE SET
                    thread_id=excluded.thread_id,
                    history_id=excluded.history_id,
                    status=excluded.status,
                    draft_id=excluded.draft_id,
                    error=excluded.error,
                    updated_at=excluded.updated_at
                """,
                (
                    account_id,
                    message_id,
                    thread_id,
                    history_id,
                    status,
                    draft_id,
                    error[:1000],
                    now,
                    now,
                ),
            )

    def record_draft_action(
        self,
        *,
        draft_id: str,
        account_id: str,
        message_id: str,
        thread_id: str = "",
        sender: str = "",
        subject: str = "",
        preview: str = "",
    ) -> None:
        if not draft_id:
            return
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO draft_actions (
                    draft_id, account_id, message_id, thread_id, sender,
                    subject, preview, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    draft_id,
                    account_id,
                    message_id,
                    thread_id,
                    sender,
                    subject,
                    preview[:2000],
                    utc_now_iso(),
                ),
            )

    def list_draft_actions(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM draft_actions
                ORDER BY created_at DESC
                LIMIT ?
                """,
                (max(1, int(limit)),),
            ).fetchall()
        return [dict(row) for row in rows]
