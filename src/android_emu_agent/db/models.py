"""Database models and connection management."""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import aiosqlite
import structlog

from android_emu_agent.security import ensure_private_directory, ensure_private_file

if TYPE_CHECKING:
    pass

logger = structlog.get_logger()

DEFAULT_DB_PATH = Path.home() / ".android-emu-agent" / "state.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    session_id TEXT PRIMARY KEY,
    device_serial TEXT NOT NULL,
    created_at TEXT NOT NULL,
    last_activity TEXT NOT NULL,
    generation INTEGER DEFAULT 0,
    metadata TEXT DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS ref_maps (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    generation INTEGER NOT NULL,
    ref TEXT NOT NULL,
    locator_bundle TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(session_id, generation, ref)
);

CREATE INDEX IF NOT EXISTS idx_sessions_device ON sessions(device_serial);
CREATE INDEX IF NOT EXISTS idx_refs_session_gen ON ref_maps(session_id, generation);
"""


class Database:
    """Async SQLite database manager."""

    def __init__(self, db_path: Path | None = None) -> None:
        self.db_path = db_path or DEFAULT_DB_PATH
        ensure_private_directory(self.db_path.parent)
        ensure_private_file(self.db_path)
        self._connection: aiosqlite.Connection | None = None
        self._connection_lock = asyncio.Lock()

    async def connect(self) -> None:
        """Connect to database and initialize schema."""
        async with self._connection_lock:
            self._connection = await aiosqlite.connect(self.db_path)
            ensure_private_file(self.db_path)
            await self._connection.executescript(SCHEMA)
            await self._connection.commit()
            # Give back the space of ended sessions, unless another daemon is using the file.
            with contextlib.suppress(aiosqlite.OperationalError):
                await self._connection.execute("VACUUM")
        logger.info("database_connected", path=str(self.db_path))

    async def disconnect(self) -> None:
        """Close database connection."""
        async with self._connection_lock:
            if self._connection:
                await self._connection.close()
                self._connection = None
                logger.info("database_disconnected")

    @asynccontextmanager
    async def transaction(self) -> AsyncGenerator[aiosqlite.Connection, None]:
        """Context manager for database transactions."""
        async with self._connection_lock:
            if not self._connection:
                raise RuntimeError("Database not connected")
            try:
                yield self._connection
                await self._connection.commit()
            except BaseException:
                await self._connection.rollback()
                raise

    # Session operations

    async def save_session(
        self,
        session_id: str,
        device_serial: str,
        generation: int = 0,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        """Save or update a session."""
        now = datetime.now().isoformat()
        # Only overwrite metadata when the caller actually supplied some. Passing the
        # default through unconditionally reset every session's metadata to '{}' on each
        # generation bump, so the column could never hold anything.
        metadata_json = json.dumps(metadata) if metadata is not None else None
        async with self.transaction() as conn:
            await conn.execute(
                """
                INSERT INTO sessions (session_id, device_serial, created_at, last_activity, generation, metadata)
                VALUES (?, ?, ?, ?, ?, COALESCE(?, '{}'))
                ON CONFLICT(session_id) DO UPDATE SET
                    last_activity = excluded.last_activity,
                    generation = excluded.generation,
                    metadata = COALESCE(?, sessions.metadata)
                """,
                (
                    session_id,
                    device_serial,
                    now,
                    now,
                    generation,
                    metadata_json,
                    metadata_json,
                ),
            )

    async def get_session(self, session_id: str) -> dict[str, Any] | None:
        """Get session by ID."""
        async with self._connection_lock:
            if not self._connection:
                return None
            cursor = await self._connection.execute(
                "SELECT * FROM sessions WHERE session_id = ?",
                (session_id,),
            )
            row = await cursor.fetchone()
        if row:
            return {
                "session_id": row[0],
                "device_serial": row[1],
                "created_at": row[2],
                "last_activity": row[3],
                "generation": row[4],
                "metadata": json.loads(row[5]) if row[5] else {},
            }
        return None

    async def list_sessions(self) -> list[dict[str, Any]]:
        """List all sessions."""
        async with self._connection_lock:
            if not self._connection:
                return []
            cursor = await self._connection.execute(
                "SELECT * FROM sessions ORDER BY last_activity DESC"
            )
            rows = await cursor.fetchall()
        return [
            {
                "session_id": row[0],
                "device_serial": row[1],
                "created_at": row[2],
                "last_activity": row[3],
                "generation": row[4],
            }
            for row in rows
        ]

    async def delete_session(self, session_id: str) -> None:
        """Delete a session and its refs."""
        async with self.transaction() as conn:
            await conn.execute("DELETE FROM ref_maps WHERE session_id = ?", (session_id,))
            await conn.execute("DELETE FROM sessions WHERE session_id = ?", (session_id,))

    # Ref operations

    async def save_refs(
        self,
        session_id: str,
        generation: int,
        refs: list[dict[str, Any]],
    ) -> None:
        """Save refs for a snapshot generation."""
        now = datetime.now().isoformat()
        async with self.transaction() as conn:
            await conn.executemany(
                """
                INSERT INTO ref_maps (session_id, generation, ref, locator_bundle, created_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(session_id, generation, ref) DO UPDATE SET
                    locator_bundle = excluded.locator_bundle
                """,
                [(session_id, generation, r["ref"], json.dumps(r), now) for r in refs],
            )

    async def get_ref(
        self,
        session_id: str,
        generation: int,
        ref: str,
    ) -> dict[str, Any] | None:
        """Get a specific ref from a generation."""
        async with self._connection_lock:
            if not self._connection:
                return None
            cursor = await self._connection.execute(
                "SELECT locator_bundle FROM ref_maps WHERE session_id = ? AND generation = ? AND ref = ?",
                (session_id, generation, ref),
            )
            row = await cursor.fetchone()
        if row:
            return cast(dict[str, Any], json.loads(row[0]))
        return None

    async def get_ref_any_generation(
        self,
        session_id: str,
        ref: str,
    ) -> tuple[int, dict[str, Any]] | None:
        """Get a ref only when its token identifies one stored generation."""
        async with self._connection_lock:
            if not self._connection:
                return None
            cursor = await self._connection.execute(
                """
                SELECT generation, locator_bundle
                FROM ref_maps
                WHERE session_id = ? AND ref = ?
                ORDER BY generation DESC
                LIMIT 2
                """,
                (session_id, ref),
            )
            rows = list(await cursor.fetchall())
        if not rows:
            return None
        if len(rows) > 1:
            logger.warning(
                "ambiguous_persisted_ref_rejected",
                session_id=session_id,
                ref=ref,
                generations=[row[0] for row in rows],
            )
            return None
        row = rows[0]
        return row[0], cast(dict[str, Any], json.loads(row[1]))

    async def get_refs_for_generation(
        self,
        session_id: str,
        generation: int,
    ) -> list[dict[str, Any]]:
        """Get all ref payloads for a specific generation."""
        async with self._connection_lock:
            if not self._connection:
                return []
            cursor = await self._connection.execute(
                """
                SELECT locator_bundle
                FROM ref_maps
                WHERE session_id = ? AND generation = ?
                ORDER BY id ASC
                """,
                (session_id, generation),
            )
            rows = await cursor.fetchall()
        return [cast(dict[str, Any], json.loads(row[0])) for row in rows]

    async def cleanup_old_refs(
        self,
        session_id: str,
        current_generation: int,
        keep_generations: int = 3,
    ) -> None:
        """Keep exactly ``keep_generations`` ending at the current generation."""
        if keep_generations < 1:
            raise ValueError("keep_generations must be at least 1")
        if not self._connection:
            return
        cutoff = current_generation - keep_generations + 1
        async with self.transaction() as conn:
            await conn.execute(
                "DELETE FROM ref_maps WHERE session_id = ? AND generation < ?",
                (session_id, cutoff),
            )
