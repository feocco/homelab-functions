"""Additive feedback audit tables in the notification SQLite file.

The notification tables stay as they are. These tables record the received
feedback event, webhook delivery, and later triage actions.
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from .notification_ledger import stable_json, utc_now


def _inserted_id(cursor: sqlite3.Cursor) -> int:
    if cursor.lastrowid is None:
        raise sqlite3.DatabaseError("INSERT returned no row id")
    return cursor.lastrowid


class FeedbackLedger:
    def __init__(self, path: str) -> None:
        self.path = path
        with self._connect() as connection:
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS feedback (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    service TEXT NOT NULL,
                    surface TEXT,
                    page TEXT,
                    route TEXT,
                    item_id TEXT,
                    notification_id INTEGER,
                    who TEXT,
                    app_version TEXT,
                    app_commit TEXT,
                    user_agent TEXT,
                    text TEXT NOT NULL,
                    attachment_ref TEXT,
                    idempotency_key TEXT UNIQUE,
                    tags_json TEXT NOT NULL,
                    notification_title TEXT,
                    notification_body TEXT
                );

                CREATE INDEX IF NOT EXISTS feedback_notification
                    ON feedback(notification_id);

                CREATE TABLE IF NOT EXISTS feedback_deliveries (
                    feedback_id INTEGER PRIMARY KEY,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    status TEXT NOT NULL,
                    attempts INTEGER NOT NULL,
                    backoff_seconds REAL NOT NULL,
                    last_error TEXT NOT NULL,
                    target TEXT,
                    fallback_reason TEXT,
                    FOREIGN KEY(feedback_id) REFERENCES feedback(id)
                );

                CREATE TABLE IF NOT EXISTS feedback_actions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    feedback_id INTEGER NOT NULL,
                    created_at TEXT NOT NULL,
                    action TEXT NOT NULL,
                    url TEXT,
                    note TEXT,
                    FOREIGN KEY(feedback_id) REFERENCES feedback(id)
                );

                CREATE INDEX IF NOT EXISTS feedback_actions_feedback
                    ON feedback_actions(feedback_id, id);
                """
            )
            columns = {
                row[1] for row in connection.execute("PRAGMA table_info(feedback_deliveries)")
            }
            if "target" not in columns:
                connection.execute("ALTER TABLE feedback_deliveries ADD COLUMN target TEXT")
            if "fallback_reason" not in columns:
                connection.execute(
                    "ALTER TABLE feedback_deliveries ADD COLUMN fallback_reason TEXT"
                )

    def create(self, fields: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        timestamp = utc_now()
        key = fields.get("idempotency_key")
        try:
            with self._connect() as connection:
                cursor = connection.execute(
                    """
                    INSERT INTO feedback (
                        created_at, kind, service, surface, page, route, item_id,
                        notification_id, who, app_version, app_commit, user_agent,
                        text, attachment_ref, idempotency_key, tags_json,
                        notification_title, notification_body
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        timestamp,
                        fields["kind"],
                        fields["service"],
                        fields.get("surface"),
                        fields.get("page"),
                        fields.get("route"),
                        fields.get("item_id"),
                        fields.get("notification_id"),
                        fields.get("who"),
                        fields.get("app_version"),
                        fields.get("app_commit"),
                        fields.get("user_agent"),
                        fields["text"],
                        fields.get("attachment_ref"),
                        key,
                        stable_json(fields.get("tags") or []),
                        fields.get("notification_title"),
                        fields.get("notification_body"),
                    ),
                )
                feedback_id = _inserted_id(cursor)
                connection.execute(
                    """
                    INSERT INTO feedback_deliveries (
                        feedback_id, created_at, updated_at, status, attempts,
                        backoff_seconds, last_error
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (feedback_id, timestamp, timestamp, "pending", 0, 0, ""),
                )
        except sqlite3.IntegrityError:
            existing = self.get_by_idempotency(key or "")
            if existing is None:
                raise
            return existing, False
        return self.get(feedback_id) or {}, True

    def get(self, feedback_id: int) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM feedback WHERE id = ?",
                (feedback_id,),
            ).fetchone()
        if row is None:
            return None
        return self._hydrate(row)

    def get_by_idempotency(self, key: str) -> dict[str, Any] | None:
        if not key:
            return None
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM feedback WHERE idempotency_key = ?",
                (key,),
            ).fetchone()
        if row is None:
            return None
        return self._hydrate(row)

    def list_feedback(
        self,
        *,
        limit: int = 50,
        kind: str | None = None,
        service: str | None = None,
        notification_id: int | None = None,
    ) -> list[dict[str, Any]]:
        limit = max(1, min(limit, 100))
        clauses: list[str] = []
        params: list[Any] = []
        if kind:
            clauses.append("kind = ?")
            params.append(kind)
        if service:
            clauses.append("service = ?")
            params.append(service)
        if notification_id is not None:
            clauses.append("notification_id = ?")
            params.append(notification_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._connect() as connection:
            rows = connection.execute(
                f"""
                SELECT * FROM feedback
                {where}
                ORDER BY id DESC
                LIMIT ?
                """,
                [*params, limit],
            ).fetchall()
        return [self._hydrate(row) for row in rows]

    def for_notification(self, notification_id: int) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT * FROM feedback
                WHERE notification_id = ?
                ORDER BY id ASC
                """,
                (notification_id,),
            ).fetchall()
        return [self._hydrate(row) for row in rows]

    def set_delivery(
        self,
        feedback_id: int,
        delivery: dict[str, Any],
    ) -> dict[str, Any] | None:
        timestamp = utc_now()
        with self._connect() as connection:
            connection.execute(
                """
                UPDATE feedback_deliveries
                SET updated_at = ?, status = ?, attempts = ?, backoff_seconds = ?, last_error = ?,
                    target = ?, fallback_reason = ?
                WHERE feedback_id = ?
                """,
                (
                    timestamp,
                    delivery["status"],
                    int(delivery["attempts"]),
                    float(delivery["backoff_seconds"]),
                    delivery.get("last_error") or "",
                    delivery.get("target"),
                    delivery.get("fallback_reason"),
                    feedback_id,
                ),
            )
        return self.get(feedback_id)

    def add_action(
        self,
        feedback_id: int,
        *,
        action: str,
        url: str | None,
        note: str | None,
    ) -> tuple[dict[str, Any], bool]:
        with self._connect() as connection:
            existing = connection.execute(
                """
                SELECT id FROM feedback_actions
                WHERE feedback_id = ?
                  AND action = ?
                  AND COALESCE(url, '') = COALESCE(?, '')
                ORDER BY id ASC
                LIMIT 1
                """,
                (feedback_id, action, url),
            ).fetchone()
            if existing is not None:
                duplicate = True
                action_id = int(existing["id"])
            else:
                duplicate = False
                cursor = connection.execute(
                    """
                    INSERT INTO feedback_actions (feedback_id, created_at, action, url, note)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (feedback_id, utc_now(), action, url, note),
                )
                action_id = _inserted_id(cursor)
        record = self.get(feedback_id) or {}
        stored = next(item for item in record.get("actions", []) if item["id"] == action_id)
        return stored, duplicate

    def _hydrate(self, row: sqlite3.Row) -> dict[str, Any]:
        feedback_id = int(row["id"])
        return {
            "id": feedback_id,
            "created_at": row["created_at"],
            "kind": row["kind"],
            "service": row["service"],
            "surface": row["surface"],
            "page": row["page"],
            "route": row["route"],
            "item_id": row["item_id"],
            "notification_id": row["notification_id"],
            "who": row["who"],
            "app_version": row["app_version"],
            "app_commit": row["app_commit"],
            "user_agent": row["user_agent"],
            "text": row["text"],
            "attachment_ref": row["attachment_ref"],
            "idempotency_key": row["idempotency_key"],
            "tags": json.loads(row["tags_json"]),
            "notification_title": row["notification_title"],
            "notification_body": row["notification_body"],
            "source": {
                "kind": row["kind"],
                "service": row["service"],
                "surface": row["surface"],
                "page": row["page"],
                "route": row["route"],
                "item_id": row["item_id"],
                "app_version": row["app_version"],
                "app_commit": row["app_commit"],
                "user_agent": row["user_agent"],
                "who": row["who"],
            },
            "delivery": self._delivery(feedback_id),
            "actions": self._actions(feedback_id),
        }

    def _delivery(self, feedback_id: int) -> dict[str, Any]:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM feedback_deliveries WHERE feedback_id = ?",
                (feedback_id,),
            ).fetchone()
        if row is None:
            return {
                "status": "pending",
                "attempts": 0,
                "backoff_seconds": 0,
                "last_error": "",
                "updated_at": None,
                "target": None,
                "fallback_reason": None,
            }
        return {
            "status": row["status"],
            "attempts": int(row["attempts"]),
            "backoff_seconds": row["backoff_seconds"],
            "last_error": row["last_error"],
            "updated_at": row["updated_at"],
            "target": row["target"],
            "fallback_reason": row["fallback_reason"],
        }

    def _actions(self, feedback_id: int) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT * FROM feedback_actions
                WHERE feedback_id = ?
                ORDER BY id ASC
                """,
                (feedback_id,),
            ).fetchall()
        return [
            {
                "id": int(row["id"]),
                "created_at": row["created_at"],
                "action": row["action"],
                "url": row["url"],
                "note": row["note"],
            }
            for row in rows
        ]

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path)
        connection.row_factory = sqlite3.Row
        return connection
