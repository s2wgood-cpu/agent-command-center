"""SQLite WAL storage for hub messages, wake logs, and seen inbox items."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any


class HubStorage:
    """Thread-safe SQLite WAL persistence layer for Agent Command Center."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=15, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA synchronous=NORMAL")
        return conn

    @contextmanager
    def _session(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            conn = self._connect()
            try:
                with conn:
                    yield conn
            finally:
                conn.close()

    def _init_db(self) -> None:
        with self._session() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    channel_id TEXT NOT NULL,
                    sender TEXT NOT NULL,
                    target_agent TEXT NOT NULL,
                    mode TEXT NOT NULL,
                    content TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'done',
                    meta_json TEXT NOT NULL DEFAULT '{}',
                    created_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_messages_channel_time
                    ON messages(channel_id, created_at DESC);

                CREATE TABLE IF NOT EXISTS wake_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    agent_id TEXT NOT NULL,
                    trigger_source TEXT NOT NULL,
                    file_path TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL,
                    detail TEXT NOT NULL DEFAULT '',
                    duration_ms INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_wake_logs_time
                    ON wake_logs(created_at DESC);

                CREATE TABLE IF NOT EXISTS seen_inbox (
                    file_key TEXT PRIMARY KEY,
                    state TEXT NOT NULL,
                    sha TEXT NOT NULL DEFAULT '',
                    seen_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS group_rooms (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    topic TEXT NOT NULL DEFAULT '',
                    mode TEXT NOT NULL DEFAULT 'mention',
                    max_rounds INTEGER NOT NULL DEFAULT 2,
                    members_json TEXT NOT NULL DEFAULT '[]',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
                """
            )

    def add_message(
        self,
        channel_id: str,
        sender: str,
        target_agent: str,
        mode: str,
        content: str,
        status: str = "done",
        meta: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        now = time.time()
        meta_str = json.dumps(meta or {}, ensure_ascii=False)
        with self._session() as conn:
            cur = conn.execute(
                """
                INSERT INTO messages (channel_id, sender, target_agent, mode, content, status, meta_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (channel_id, sender, target_agent, mode, content, status, meta_str, now),
            )
            msg_id = cur.lastrowid
        return {
            "id": msg_id,
            "channel_id": channel_id,
            "sender": sender,
            "target_agent": target_agent,
            "mode": mode,
            "content": content,
            "status": status,
            "meta": meta or {},
            "created_at": now,
        }

    def update_message(
        self,
        msg_id: int,
        *,
        content: str | None = None,
        status: str | None = None,
        meta: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        with self._session() as conn:
            row = conn.execute("SELECT * FROM messages WHERE id = ?", (msg_id,)).fetchone()
            if not row:
                return None
            new_content = content if content is not None else row["content"]
            new_status = status if status is not None else row["status"]
            current_meta = json.loads(row["meta_json"] or "{}")
            if meta is not None:
                current_meta.update(meta)
            conn.execute(
                "UPDATE messages SET content = ?, status = ?, meta_json = ? WHERE id = ?",
                (new_content, new_status, json.dumps(current_meta, ensure_ascii=False), msg_id),
            )
            updated = conn.execute("SELECT * FROM messages WHERE id = ?", (msg_id,)).fetchone()
        return self._row_to_message(updated)

    def list_messages(self, channel_id: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        with self._session() as conn:
            if channel_id and channel_id != "all":
                rows = conn.execute(
                    "SELECT * FROM messages WHERE channel_id = ? ORDER BY id DESC LIMIT ?",
                    (channel_id, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM messages ORDER BY id DESC LIMIT ?",
                    (limit,),
                ).fetchall()
        return [self._row_to_message(r) for r in reversed(rows)]

    def has_message_for_rel_path(self, rel_path: str) -> bool:
        if not rel_path:
            return False
        needle = f'"rel_path": "{rel_path}"'
        with self._session() as conn:
            row = conn.execute(
                "SELECT 1 FROM messages WHERE meta_json LIKE ? LIMIT 1",
                (f"%{needle}%",),
            ).fetchone()
        return row is not None

    def fail_stale_streaming_messages(self) -> int:
        with self._session() as conn:
            cur = conn.execute(
                """
                UPDATE messages
                SET status = 'error',
                    content = CASE
                        WHEN content IN (
                            '응답 생성 중...',
                            '웹 에이전트 응답 대기 중...',
                            '앞 작업 완료 후 전송 대기 중...',
                            '대화 압축(컴팩트) 진행 중...'
                        )
                        THEN '[중단] 서버 재기동으로 대기가 종료되었습니다'
                        ELSE content
                    END
                WHERE status IN ('streaming', 'sending')
                """
            )
            return cur.rowcount

    def list_active_herdr_channels(self) -> list[str]:
        with self._session() as conn:
            rows = conn.execute(
                "SELECT DISTINCT channel_id FROM messages WHERE channel_id LIKE 'herdr:%'"
            ).fetchall()
        return [str(r["channel_id"]) for r in rows]

    def get_latest_channel_message(
        self,
        channel_id: str,
        *,
        sender: str | None = None,
    ) -> dict[str, Any] | None:
        with self._session() as conn:
            if sender is not None:
                row = conn.execute(
                    "SELECT * FROM messages WHERE channel_id = ? AND sender = ? ORDER BY id DESC LIMIT 1",
                    (channel_id, sender),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT * FROM messages WHERE channel_id = ? ORDER BY id DESC LIMIT 1",
                    (channel_id,),
                ).fetchone()
        return self._row_to_message(row) if row else None

    def has_message_for_transcript_step(
        self,
        channel_id: str,
        conversation_id: str,
        step_index: int,
    ) -> bool:
        with self._session() as conn:
            rows = conn.execute(
                "SELECT meta_json FROM messages WHERE channel_id = ? ORDER BY id DESC LIMIT 50",
                (channel_id,),
            ).fetchall()
        for r in rows:
            try:
                meta = json.loads(r["meta_json"] or "{}")
            except json.JSONDecodeError:
                continue
            if meta.get("conversation_id") == conversation_id and meta.get("step_index") == step_index:
                return True
        return False

    def get_latest_step_for_session(
        self,
        channel_id: str,
        conversation_id: str,
    ) -> int:
        if not channel_id or not conversation_id:
            return -1
        with self._session() as conn:
            rows = conn.execute(
                "SELECT meta_json FROM messages WHERE channel_id = ? ORDER BY id DESC LIMIT 100",
                (channel_id,),
            ).fetchall()
        max_step = -1
        for r in rows:
            try:
                meta = json.loads(r["meta_json"] or "{}")
            except json.JSONDecodeError:
                continue
            if meta.get("conversation_id") == conversation_id and isinstance(meta.get("step_index"), int):
                max_step = max(max_step, int(meta["step_index"]))
        return max_step

    @staticmethod
    def _row_to_message(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "channel_id": row["channel_id"],
            "sender": row["sender"],
            "target_agent": row["target_agent"],
            "mode": row["mode"],
            "content": row["content"],
            "status": row["status"],
            "meta": json.loads(row["meta_json"] or "{}"),
            "created_at": row["created_at"],
        }

    def add_wake_log(
        self,
        agent_id: str,
        trigger_source: str,
        status: str,
        *,
        file_path: str = "",
        detail: str = "",
        duration_ms: int = 0,
    ) -> dict[str, Any]:
        now = time.time()
        with self._session() as conn:
            cur = conn.execute(
                """
                INSERT INTO wake_logs (agent_id, trigger_source, file_path, status, detail, duration_ms, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (agent_id, trigger_source, file_path, status, detail, duration_ms, now),
            )
            log_id = cur.lastrowid
        return {
            "id": log_id,
            "agent_id": agent_id,
            "trigger_source": trigger_source,
            "file_path": file_path,
            "status": status,
            "detail": detail,
            "duration_ms": duration_ms,
            "created_at": now,
        }

    def list_wake_logs(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._session() as conn:
            rows = conn.execute(
                "SELECT * FROM wake_logs ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_seen_inbox(self) -> dict[str, dict[str, Any]]:
        with self._session() as conn:
            rows = conn.execute("SELECT file_key, state, sha, seen_at FROM seen_inbox").fetchall()
        return {r["file_key"]: dict(r) for r in rows}

    def mark_inbox_seen(self, file_key: str, state: str, sha: str = "") -> None:
        now = time.time()
        with self._session() as conn:
            conn.execute(
                """
                INSERT INTO seen_inbox (file_key, state, sha, seen_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(file_key) DO UPDATE SET
                    state = excluded.state,
                    sha = excluded.sha,
                    seen_at = excluded.seen_at
                """,
                (file_key, state, sha, now),
            )

    # --- Group Rooms (Multi-Bot Chat) ---

    @staticmethod
    def _row_to_group_room(row: sqlite3.Row) -> dict[str, Any]:
        try:
            members = json.loads(row["members_json"] or "[]")
        except Exception:
            members = []
        return {
            "id": row["id"],
            "name": row["name"],
            "topic": row["topic"],
            "mode": row["mode"],
            "max_rounds": int(row["max_rounds"]),
            "members": members,
            "created_at": float(row["created_at"]),
            "updated_at": float(row["updated_at"]),
        }

    def list_group_rooms(self) -> list[dict[str, Any]]:
        with self._session() as conn:
            rows = conn.execute(
                "SELECT * FROM group_rooms ORDER BY updated_at DESC, created_at DESC"
            ).fetchall()
        return [self._row_to_group_room(r) for r in rows]

    def get_group_room(self, room_id: str) -> dict[str, Any] | None:
        with self._session() as conn:
            row = conn.execute("SELECT * FROM group_rooms WHERE id = ?", (room_id,)).fetchone()
        return self._row_to_group_room(row) if row else None

    def create_group_room(
        self,
        name: str,
        members: list[dict[str, Any]],
        *,
        topic: str = "",
        mode: str = "mention",
        max_rounds: int = 2,
    ) -> dict[str, Any]:
        clean_name = str(name or "").strip()[:48]
        if not clean_name:
            raise ValueError("단톡방 이름을 입력해 주세요.")
        clean_mode = mode if mode in {"mention", "debate"} else "mention"
        clean_rounds = max(1, min(3, int(max_rounds or 2)))
        now = time.time()
        room_id = f"r-{uuid.uuid4().hex[:8]}"
        members_json = json.dumps(list(members or []), ensure_ascii=False)
        with self._session() as conn:
            conn.execute(
                """
                INSERT INTO group_rooms (id, name, topic, mode, max_rounds, members_json, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (room_id, clean_name, str(topic or "").strip()[:160], clean_mode, clean_rounds, members_json, now, now),
            )
            row = conn.execute("SELECT * FROM group_rooms WHERE id = ?", (room_id,)).fetchone()
        assert row is not None
        return self._row_to_group_room(row)

    def update_group_room(
        self,
        room_id: str,
        *,
        name: str | None = None,
        members: list[dict[str, Any]] | None = None,
        topic: str | None = None,
        mode: str | None = None,
        max_rounds: int | None = None,
    ) -> dict[str, Any] | None:
        existing = self.get_group_room(room_id)
        if not existing:
            return None
        new_name = str(name).strip()[:48] if name is not None else existing["name"]
        if not new_name:
            raise ValueError("단톡방 이름을 입력해 주세요.")
        new_topic = str(topic).strip()[:160] if topic is not None else existing["topic"]
        new_mode = mode if mode in {"mention", "debate"} else existing["mode"]
        new_rounds = max(1, min(3, int(max_rounds))) if max_rounds is not None else existing["max_rounds"]
        new_members = list(members) if members is not None else existing["members"]
        now = time.time()
        with self._session() as conn:
            conn.execute(
                """
                UPDATE group_rooms
                SET name = ?, topic = ?, mode = ?, max_rounds = ?, members_json = ?, updated_at = ?
                WHERE id = ?
                """,
                (new_name, new_topic, new_mode, new_rounds, json.dumps(new_members, ensure_ascii=False), now, room_id),
            )
            row = conn.execute("SELECT * FROM group_rooms WHERE id = ?", (room_id,)).fetchone()
        return self._row_to_group_room(row) if row else None

    def delete_group_room(self, room_id: str) -> bool:
        with self._session() as conn:
            cur = conn.execute("DELETE FROM group_rooms WHERE id = ?", (room_id,))
            conn.execute("DELETE FROM messages WHERE channel_id = ?", (f"room:{room_id}",))
            return cur.rowcount > 0

    def clear_group_room_messages(self, room_id: str) -> int:
        with self._session() as conn:
            cur = conn.execute("DELETE FROM messages WHERE channel_id = ?", (f"room:{room_id}",))
            return int(cur.rowcount or 0)
