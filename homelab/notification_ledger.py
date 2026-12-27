from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
from typing import Any, Iterator

from .availability_tag import ANSWERED_PREFIX, EPISODE_PREFIX
from .credits import CreditSnapshot, empty_snapshot, snapshot_from_mapping, snapshot_parameters


REPAGE_AFTER = timedelta(hours=3, minutes=45)
"""How long an unanswered, still-firing availability alert stays quiet. Just under the Grafana 4 hour repeat_interval, so the repeat lands after the window."""


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass(frozen=True)
class NotificationLedger:
    path: str

    def __post_init__(self) -> None:
        db_path = Path(self.path)
        db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as connection:
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS notifications (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    status TEXT NOT NULL,
                    title TEXT NOT NULL,
                    message TEXT NOT NULL,
                    tag TEXT,
                    group_name TEXT,
                    url TEXT,
                    ha_context_id TEXT,
                    payload_json TEXT NOT NULL,
                    service_data_json TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS notification_actions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    notification_id INTEGER,
                    created_at TEXT NOT NULL,
                    action TEXT NOT NULL,
                    tag TEXT,
                    group_name TEXT,
                    reply_text TEXT,
                    event_json TEXT NOT NULL,
                    FOREIGN KEY(notification_id) REFERENCES notifications(id)
                );

                CREATE TABLE IF NOT EXISTS workflow_reports (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    status TEXT NOT NULL,
                    workflow_slug TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    source TEXT,
                    notification_id INTEGER,
                    event_json TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS schema_migrations (
                    version INTEGER PRIMARY KEY,
                    applied_at TEXT NOT NULL
                );
                """
            )
            self._apply_migrations(connection)

    def read_credit_snapshot(self, provider: str) -> CreditSnapshot:
        uri = f"{Path(self.path).resolve().as_uri()}?mode=ro"
        connection = sqlite3.connect(uri, uri=True)
        connection.row_factory = sqlite3.Row
        try:
            return self.load_credit_snapshot(connection, provider)
        finally:
            connection.close()

    def load_credit_snapshot(self, connection: sqlite3.Connection, provider: str) -> CreditSnapshot:
        row = connection.execute(
            "SELECT * FROM credit_provider_state WHERE provider = ?",
            (provider,),
        ).fetchone()
        if row is None:
            return empty_snapshot(provider)
        return snapshot_from_mapping(row)

    def save_credit_snapshot(self, connection: sqlite3.Connection, snapshot: CreditSnapshot) -> None:
        connection.execute(
            """
            INSERT INTO credit_provider_state (
                provider, state, balance_usd, daily_burn_usd, services_json, error_count,
                last_transition_at, last_push_at, last_push_kind, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(provider) DO UPDATE SET
                state = excluded.state,
                balance_usd = excluded.balance_usd,
                daily_burn_usd = excluded.daily_burn_usd,
                services_json = excluded.services_json,
                error_count = excluded.error_count,
                last_transition_at = excluded.last_transition_at,
                last_push_at = excluded.last_push_at,
                last_push_kind = excluded.last_push_kind,
                updated_at = excluded.updated_at
            """,
            snapshot_parameters(snapshot),
        )

    def list_credit_snapshots(self) -> list[CreditSnapshot]:
        with self._connect() as connection:
            rows = connection.execute("SELECT * FROM credit_provider_state").fetchall()
        return [snapshot_from_mapping(row) for row in rows]

    def mark_credit_push(self, provider: str, push_kind: str, pushed_at: str) -> None:
        with self.immediate() as connection:
            connection.execute(
                """
                UPDATE credit_provider_state
                SET last_push_at = ?,
                    last_push_kind = ?,
                    services_json = CASE WHEN ? = 'recovered' THEN '[]' ELSE services_json END,
                    error_count = CASE WHEN ? = 'recovered' THEN 0 ELSE error_count END,
                    updated_at = ?
                WHERE provider = ?
                """,
                (pushed_at, push_kind, push_kind, push_kind, pushed_at, provider),
            )

    @contextmanager
    def immediate(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(self.path)
        connection.row_factory = sqlite3.Row
        connection.isolation_level = None
        try:
            connection.execute("BEGIN IMMEDIATE")
            yield connection
            connection.execute("COMMIT")
        except BaseException:
            try:
                connection.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            connection.close()

    def _apply_migrations(self, connection: sqlite3.Connection) -> None:
        pending_source_bot = connection.execute(
            "SELECT version FROM schema_migrations WHERE version = 2"
        ).fetchone()
        if pending_source_bot is None:
            self._backup_before_source_bot()
        connection.execute("BEGIN IMMEDIATE")
        try:
            applied = connection.execute(
                "SELECT version FROM schema_migrations WHERE version = 1"
            ).fetchone()
            if applied is None:
                connection.execute(
                    """
                    CREATE TABLE IF NOT EXISTS credit_provider_state (
                        provider TEXT PRIMARY KEY,
                        state TEXT NOT NULL,
                        balance_usd REAL,
                        daily_burn_usd REAL,
                        services_json TEXT NOT NULL,
                        error_count INTEGER NOT NULL,
                        last_transition_at TEXT,
                        last_push_at TEXT,
                        last_push_kind TEXT,
                        updated_at TEXT NOT NULL
                    )
                    """
                )
                connection.execute(
                    "INSERT INTO schema_migrations (version, applied_at) VALUES (1, ?)",
                    (utc_now(),),
                )
            applied_source_bot = connection.execute(
                "SELECT version FROM schema_migrations WHERE version = 2"
            ).fetchone()
            if applied_source_bot is None:
                columns = {
                    row[1] for row in connection.execute("PRAGMA table_info(notifications)")
                }
                if "source_bot" not in columns:
                    connection.execute("ALTER TABLE notifications ADD COLUMN source_bot TEXT")
                connection.execute(
                    "INSERT INTO schema_migrations (version, applied_at) VALUES (2, ?)",
                    (utc_now(),),
                )
            connection.commit()
        except Exception:
            connection.rollback()
            raise

    def _backup_before_source_bot(self) -> None:
        backup_path = Path(f"{self.path}.pre-migration-2.bak")
        if backup_path.exists() or not Path(self.path).exists():
            return
        source = sqlite3.connect(self.path)
        destination = sqlite3.connect(backup_path)
        try:
            source.backup(destination)
        finally:
            destination.close()
            source.close()

    def record_sent(
        self,
        notification: dict[str, Any],
        service_data: dict[str, Any],
        *,
        ha_context_id: str | None,
    ) -> dict[str, Any]:
        timestamp = utc_now()
        with self._connect() as connection:
            cursor = connection.execute(
                """
                INSERT INTO notifications (
                    created_at, updated_at, status, title, message, tag, group_name,
                    url, ha_context_id, payload_json, service_data_json, source_bot
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    timestamp,
                    timestamp,
                    "sent",
                    notification["title"],
                    notification["message"],
                    notification.get("tag"),
                    notification.get("group"),
                    notification.get("url"),
                    ha_context_id,
                    stable_json(notification),
                    stable_json(service_data),
                    notification.get("source_bot"),
                ),
            )
            notification_id = int(cursor.lastrowid)

        return self.get_notification(notification_id) or {}

    def begin_or_dedupe(self, notification: dict[str, Any]) -> int | None:
        """Reserve a send, or skip it when the alert it belongs to was already handled.

        Two tags are deduped. An avail- tag is one outage episode. A responded
        row blocks forever. A sent -firing row blocks for REPAGE_AFTER (3h45m), so an
        unanswered alert pages again once that long has passed, and a sent
        -resolved row blocks forever. A pending row blocks for two minutes so a
        crash cannot silence the later raw alert, and a failed row never blocks
        a retry. An alert- tag is any other Grafana alert: only a responded row
        blocks, so an unanswered alert still repeats but one Joe answered does
        not. A new start time after the alert clears gives a new tag.
        """
        tag = notification.get("tag")
        episode = isinstance(tag, str) and tag.startswith(EPISODE_PREFIX)
        answered_only = isinstance(tag, str) and tag.startswith(ANSWERED_PREFIX)
        if not (episode or answered_only):
            return self.begin_notification(notification)
        timestamp = utc_now()
        now = datetime.now(timezone.utc)
        pending_cutoff = now - timedelta(minutes=2)
        repage_cutoff = now - REPAGE_AFTER
        repages = isinstance(tag, str) and tag.endswith("-firing")
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            rows = connection.execute(
                "SELECT status, updated_at FROM notifications WHERE tag = ?",
                (tag,),
            ).fetchall()
            for row in rows:
                status = row["status"]
                if status == "responded":
                    connection.rollback()
                    return None
                if not episode or status not in {"sent", "pending"}:
                    continue
                updated = datetime.fromisoformat(str(row["updated_at"]))
                if updated.tzinfo is None:
                    updated = updated.replace(tzinfo=timezone.utc)
                if status == "pending":
                    blocks = updated >= pending_cutoff
                else:
                    blocks = updated >= repage_cutoff if repages else True
                if blocks:
                    connection.rollback()
                    return None
            cursor = connection.execute(
                """
                INSERT INTO notifications (
                    created_at, updated_at, status, title, message, tag, group_name,
                    url, ha_context_id, payload_json, service_data_json, source_bot
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    timestamp,
                    timestamp,
                    "pending",
                    notification["title"],
                    notification["message"],
                    tag,
                    notification.get("group"),
                    notification.get("url"),
                    None,
                    stable_json(notification),
                    stable_json({}),
                    notification.get("source_bot"),
                ),
            )
            connection.commit()
            return int(cursor.lastrowid)
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def begin_notification(self, notification: dict[str, Any]) -> int:
        timestamp = utc_now()
        with self._connect() as connection:
            cursor = connection.execute(
                """
                INSERT INTO notifications (
                    created_at, updated_at, status, title, message, tag, group_name,
                    url, ha_context_id, payload_json, service_data_json, source_bot
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    timestamp,
                    timestamp,
                    "pending",
                    notification["title"],
                    notification["message"],
                    notification.get("tag"),
                    notification.get("group"),
                    notification.get("url"),
                    None,
                    stable_json(notification),
                    stable_json({}),
                    notification.get("source_bot"),
                ),
            )
            return int(cursor.lastrowid)

    def finish_notification(
        self,
        notification_id: int,
        notification: dict[str, Any],
        service_data: dict[str, Any],
        *,
        ha_context_id: str | None,
    ) -> dict[str, Any]:
        timestamp = utc_now()
        with self._connect() as connection:
            connection.execute(
                """
                UPDATE notifications
                SET updated_at = ?, status = ?, title = ?, message = ?, tag = ?,
                    group_name = ?, url = ?, ha_context_id = ?, payload_json = ?,
                    service_data_json = ?
                WHERE id = ?
                """,
                (
                    timestamp,
                    "sent",
                    notification["title"],
                    notification["message"],
                    notification.get("tag"),
                    notification.get("group"),
                    notification.get("url"),
                    ha_context_id,
                    stable_json(notification),
                    stable_json(service_data),
                    notification_id,
                ),
            )
        return self.get_notification(notification_id) or {}

    def fail_notification(self, notification_id: int) -> None:
        """Keep the reserved row as an audited failed send.

        The row is reserved before the Home Assistant call so the Feedback
        action can carry its id. A failed send stays in the ledger as
        `failed` and is never matched to later phone actions.
        """
        with self._connect() as connection:
            connection.execute(
                "UPDATE notifications SET status = 'failed', updated_at = ? WHERE id = ? AND status = 'pending'",
                (utc_now(), notification_id),
            )

    def record_action(self, action_event: dict[str, Any]) -> dict[str, Any]:
        timestamp = utc_now()
        tag = action_event.get("tag")
        group = action_event.get("group")
        event_json = stable_json(action_event.get("event") or {})
        existing = self._existing_action(action=action_event["action"], tag=tag, group=group, event_json=event_json)
        if existing is not None:
            return existing

        explicit = action_event.get("notification_id")
        if isinstance(explicit, int) and explicit > 0 and self.get_notification(explicit) is not None:
            notification_id = explicit
        else:
            notification_id = self._latest_matching_notification_id(tag=tag, group=group)

        with self._connect() as connection:
            cursor = connection.execute(
                """
                INSERT INTO notification_actions (
                    notification_id, created_at, action, tag, group_name, reply_text, event_json
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    notification_id,
                    timestamp,
                    action_event["action"],
                    tag,
                    group,
                    action_event.get("reply_text"),
                    event_json,
                ),
            )
            action_id = int(cursor.lastrowid)
            if notification_id is not None:
                connection.execute(
                    "UPDATE notifications SET status = ?, updated_at = ? WHERE id = ?",
                    ("responded", timestamp, notification_id),
                )

        return {
            "status": "recorded",
            "action_id": action_id,
            "notification_id": notification_id,
        }

    def _existing_action(
        self,
        *,
        action: str,
        tag: str | None,
        group: str | None,
        event_json: str,
    ) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT id, notification_id FROM notification_actions
                WHERE action = ?
                  AND COALESCE(tag, '') = COALESCE(?, '')
                  AND COALESCE(group_name, '') = COALESCE(?, '')
                  AND event_json = ?
                ORDER BY id ASC
                LIMIT 1
                """,
                (action, tag, group, event_json),
            ).fetchone()
        if row is None:
            return None
        return {
            "status": "recorded",
            "action_id": int(row["id"]),
            "notification_id": row["notification_id"],
        }

    def list_notifications(
        self,
        *,
        limit: int = 50,
        group: str | None = None,
        tag: str | None = None,
    ) -> list[dict[str, Any]]:
        limit = max(1, min(limit, 100))
        clauses: list[str] = []
        params: list[Any] = []
        if group:
            clauses.append("group_name = ?")
            params.append(group)
        if tag:
            clauses.append("tag = ?")
            params.append(tag)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._connect() as connection:
            rows = connection.execute(
                f"""
                SELECT * FROM notifications
                {where}
                ORDER BY id DESC
                LIMIT ?
                """,
                [*params, limit],
            ).fetchall()
        return [self._notification_from_row(row) for row in rows]

    def record_workflow_report(self, report: dict[str, Any]) -> dict[str, Any]:
        timestamp = utc_now()
        with self._connect() as connection:
            cursor = connection.execute(
                """
                INSERT INTO workflow_reports (
                    created_at, updated_at, status, workflow_slug, summary,
                    source, notification_id, event_json
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    timestamp,
                    timestamp,
                    "reported",
                    report["workflow_slug"],
                    report["summary"],
                    report.get("source"),
                    report.get("notification_id"),
                    stable_json(report.get("event") or {}),
                ),
            )
            report_id = int(cursor.lastrowid)

        return self.get_workflow_report(report_id) or {}

    def list_workflow_reports(
        self,
        *,
        limit: int = 50,
        workflow: str | None = None,
    ) -> list[dict[str, Any]]:
        limit = max(1, min(limit, 100))
        clauses: list[str] = []
        params: list[Any] = []
        if workflow:
            clauses.append("workflow_slug = ?")
            params.append(workflow)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._connect() as connection:
            rows = connection.execute(
                f"""
                SELECT * FROM workflow_reports
                {where}
                ORDER BY id DESC
                LIMIT ?
                """,
                [*params, limit],
            ).fetchall()
        return [self._workflow_report_from_row(row) for row in rows]

    def get_workflow_report(self, report_id: int) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM workflow_reports WHERE id = ?",
                (report_id,),
            ).fetchone()
        return self._workflow_report_from_row(row) if row else None

    def get_notification(self, notification_id: int) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM notifications WHERE id = ?",
                (notification_id,),
            ).fetchone()
        return self._notification_from_row(row) if row else None

    def _latest_matching_notification_id(
        self,
        *,
        tag: str | None,
        group: str | None,
    ) -> int | None:
        if not tag:
            return None
        clauses = ["tag = ?", "status != 'failed'"]
        params: list[Any] = [tag]
        if group:
            clauses.append("group_name = ?")
            params.append(group)
        with self._connect() as connection:
            row = connection.execute(
                f"""
                SELECT id FROM notifications
                WHERE {' AND '.join(clauses)}
                ORDER BY id DESC
                LIMIT 1
                """,
                params,
            ).fetchone()
        return int(row["id"]) if row else None

    def _notification_from_row(self, row: sqlite3.Row) -> dict[str, Any]:
        actions = self._actions_for_notification(int(row["id"]))
        return {
            "id": int(row["id"]),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "status": row["status"],
            "title": row["title"],
            "message": row["message"],
            "tag": row["tag"],
            "group": row["group_name"],
            "url": row["url"],
            "ha_context_id": row["ha_context_id"],
            "payload": json.loads(row["payload_json"]),
            "service_data": json.loads(row["service_data_json"]),
            "source_bot": row["source_bot"],
            "actions": actions,
        }

    def _actions_for_notification(self, notification_id: int) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT * FROM notification_actions
                WHERE notification_id = ?
                ORDER BY id ASC
                """,
                (notification_id,),
            ).fetchall()
        return [
            {
                "id": int(row["id"]),
                "created_at": row["created_at"],
                "action": row["action"],
                "tag": row["tag"],
                "group": row["group_name"],
                "reply_text": row["reply_text"],
                "event": json.loads(row["event_json"]),
            }
            for row in rows
        ]

    def _workflow_report_from_row(self, row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": int(row["id"]),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "status": row["status"],
            "workflow_slug": row["workflow_slug"],
            "summary": row["summary"],
            "source": row["source"],
            "notification_id": row["notification_id"],
            "event": json.loads(row["event_json"]),
        }

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path)
        connection.row_factory = sqlite3.Row
        return connection


def stable_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)
