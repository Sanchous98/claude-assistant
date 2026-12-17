"""SQLite mapping between Slack conversations and Claude SDK session IDs."""

from __future__ import annotations

import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path

from .config import env_path


def conversation_key(channel: str, thread_ts: str) -> str:
    return f"{channel}:{thread_ts}"


class SessionStore:
    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False, timeout=30)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS slack_sessions (
                conversation_key TEXT PRIMARY KEY,
                session_id TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        self._conn.commit()

    @classmethod
    def from_env(cls) -> "SessionStore":
        state_dir = env_path("STATE_DIR", "/data/state")
        return cls(state_dir / "sessions.db")

    @staticmethod
    def _now() -> str:
        return datetime.now(timezone.utc).isoformat(timespec="seconds")

    def get(self, key: str) -> str | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT session_id FROM slack_sessions WHERE conversation_key = ?", (key,)
            ).fetchone()
        return str(row[0]) if row else None

    def has(self, key: str) -> bool:
        return self.get(key) is not None

    def set(self, key: str, session_id: str) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO slack_sessions(conversation_key, session_id, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(conversation_key) DO UPDATE SET
                    session_id = excluded.session_id,
                    updated_at = excluded.updated_at
                """,
                (key, str(session_id), self._now()),
            )
            self._conn.commit()

    def delete(self, key: str) -> bool:
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM slack_sessions WHERE conversation_key = ?", (key,)
            )
            self._conn.commit()
            return cur.rowcount > 0

    def count(self) -> int:
        with self._lock:
            row = self._conn.execute("SELECT COUNT(*) FROM slack_sessions").fetchone()
        return int(row[0]) if row else 0

    def close(self) -> None:
        with self._lock:
            self._conn.close()
