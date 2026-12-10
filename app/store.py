from __future__ import annotations

import asyncio
import logging
import sqlite3
from collections import deque
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import AsyncGenerator, Deque, List, Optional, Set, Tuple
from uuid import uuid4

from app.config import Settings

logger = logging.getLogger(__name__)


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def format_iso_utc(dt: Optional[datetime]) -> Optional[str]:
    if dt is None:
        return None
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def parse_iso_utc(value: Optional[str]) -> Optional[datetime]:
    if value is None:
        return None
    normalized = value[:-1] + "+00:00" if value.endswith("Z") else value
    return datetime.fromisoformat(normalized).astimezone(timezone.utc)


@dataclass(frozen=True)
class PhotoRecord:
    """Immutable snapshot of a stored photo and its frontend display state."""

    id: str
    filename: str
    mime_type: str
    size_bytes: int
    file_path: Path
    caption: Optional[str]
    author: Optional[str]
    status: str  # "ACTIVE" | "QUEUED" | "ARCHIVED"
    ttl_seconds: int
    uploaded_at: datetime
    activated_at: Optional[datetime] = None
    expires_at: Optional[datetime] = None
    archived_at: Optional[datetime] = None

    def remaining_seconds(self, at: datetime) -> float:
        if self.status == "ARCHIVED":
            return 0.0
        if self.status == "QUEUED" or self.expires_at is None:
            return float(self.ttl_seconds)
        return max(0.0, (self.expires_at - at).total_seconds())


@dataclass(frozen=True)
class FeedStateSnapshot:
    """Consistent point-in-time snapshot of the one-at-a-time frontend feed."""

    current_photo: Optional[PhotoRecord]
    queue_length: int
    server_time: datetime


class QueueFullError(Exception):
    """Raised when the display queue has reached its configured capacity."""


class PhotoNotActiveError(Exception):
    """Raised when trying to dismiss a photo that is not currently active."""


class EphemeralPhotoStore:
    """Persistent SQLite + disk-backed photo store with ephemeral one-at-a-time frontend display.

    Uploaded photos and their metadata are persisted permanently on the backend.
    Only the frontend presentation is ephemeral: a single photo is ACTIVE for its
    TTL (or until dismissed), then transitions to ARCHIVED while the next QUEUED
    photo is promoted.
    """

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._lock: Optional[asyncio.Lock] = None
        self._wakeup: Optional[asyncio.Event] = None
        self._active: Optional[PhotoRecord] = None
        self._queue: Deque[PhotoRecord] = deque()
        self._next_queue_order: int = 1
        self._subscribers: Set[asyncio.Queue] = set()
        self._expiry_task: Optional[asyncio.Task] = None
        self._stopped = False

    def _get_lock(self) -> asyncio.Lock:
        if self._lock is None:
            self._lock = asyncio.Lock()
        return self._lock

    def _get_wakeup(self) -> asyncio.Event:
        if self._wakeup is None:
            self._wakeup = asyncio.Event()
        return self._wakeup

    @property
    def settings(self) -> Settings:
        return self._settings

    async def start(self) -> None:
        """Initialize persistent storage, restore pending display queue, and start expiry loop."""
        self._stopped = False
        self._lock = asyncio.Lock()
        self._wakeup = asyncio.Event()
        await asyncio.to_thread(self._init_storage_and_restore)
        if self._expiry_task is None or self._expiry_task.done():
            self._expiry_task = asyncio.create_task(self._expiration_loop(), name="snaplab-expiry")

    async def stop(self) -> None:
        """Stop background expiration loop while preserving all stored photos on disk and in DB."""
        self._stopped = True
        self._get_wakeup().set()
        if self._expiry_task is not None:
            self._expiry_task.cancel()
            try:
                await self._expiry_task
            except asyncio.CancelledError:
                pass
            self._expiry_task = None

        async with self._get_lock():
            self._subscribers.clear()

    def _connect_db(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self._settings.database_path)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_storage_and_restore(self) -> None:
        self._settings.media_dir.mkdir(parents=True, exist_ok=True)
        self._settings.database_path.parent.mkdir(parents=True, exist_ok=True)

        with self._connect_db() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS photos (
                    id TEXT PRIMARY KEY,
                    filename TEXT NOT NULL,
                    mime_type TEXT NOT NULL,
                    size_bytes INTEGER NOT NULL,
                    file_path TEXT NOT NULL,
                    caption TEXT,
                    author TEXT,
                    status TEXT NOT NULL,
                    ttl_seconds INTEGER NOT NULL,
                    uploaded_at TEXT NOT NULL,
                    activated_at TEXT,
                    expires_at TEXT,
                    archived_at TEXT,
                    queue_order INTEGER NOT NULL DEFAULT 0
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_photos_status_order ON photos(status, queue_order, uploaded_at)"
            )

            active_row = conn.execute(
                "SELECT * FROM photos WHERE status = 'ACTIVE' LIMIT 1"
            ).fetchone()
            queued_rows = conn.execute(
                "SELECT * FROM photos WHERE status = 'QUEUED' ORDER BY queue_order ASC, uploaded_at ASC"
            ).fetchall()
            max_order_row = conn.execute("SELECT COALESCE(MAX(queue_order), 0) AS max_order FROM photos").fetchone()

        self._active = self._row_to_record(active_row) if active_row is not None else None
        self._queue = deque(self._row_to_record(row) for row in queued_rows)
        self._next_queue_order = int(max_order_row["max_order"]) + 1 if max_order_row else 1

        now = utc_now()
        self._advance_if_expired_sync(now)

    @staticmethod
    def _row_to_record(row: sqlite3.Row) -> PhotoRecord:
        return PhotoRecord(
            id=row["id"],
            filename=row["filename"],
            mime_type=row["mime_type"],
            size_bytes=int(row["size_bytes"]),
            file_path=Path(row["file_path"]),
            caption=row["caption"],
            author=row["author"],
            status=row["status"],
            ttl_seconds=int(row["ttl_seconds"]),
            uploaded_at=parse_iso_utc(row["uploaded_at"]) or utc_now(),
            activated_at=parse_iso_utc(row["activated_at"]),
            expires_at=parse_iso_utc(row["expires_at"]),
            archived_at=parse_iso_utc(row["archived_at"]),
        )

    def _db_insert_photo(self, record: PhotoRecord, queue_order: int) -> None:
        with self._connect_db() as conn:
            conn.execute(
                """
                INSERT INTO photos (
                    id, filename, mime_type, size_bytes, file_path,
                    caption, author, status, ttl_seconds,
                    uploaded_at, activated_at, expires_at, archived_at, queue_order
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record.id,
                    record.filename,
                    record.mime_type,
                    record.size_bytes,
                    str(record.file_path),
                    record.caption,
                    record.author,
                    record.status,
                    record.ttl_seconds,
                    format_iso_utc(record.uploaded_at),
                    format_iso_utc(record.activated_at),
                    format_iso_utc(record.expires_at),
                    format_iso_utc(record.archived_at),
                    queue_order,
                ),
            )

    def _db_apply_transition(
        self,
        archived_record: Optional[PhotoRecord],
        activated_record: Optional[PhotoRecord],
    ) -> None:
        with self._connect_db() as conn:
            if archived_record is not None:
                conn.execute(
                    """
                    UPDATE photos
                    SET status = 'ARCHIVED', archived_at = ?
                    WHERE id = ?
                    """,
                    (format_iso_utc(archived_record.archived_at), archived_record.id),
                )
            if activated_record is not None:
                conn.execute(
                    """
                    UPDATE photos
                    SET status = 'ACTIVE', activated_at = ?, expires_at = ?
                    WHERE id = ?
                    """,
                    (
                        format_iso_utc(activated_record.activated_at),
                        format_iso_utc(activated_record.expires_at),
                        activated_record.id,
                    ),
                )

    def _db_get_photo(self, photo_id: str) -> Optional[PhotoRecord]:
        with self._connect_db() as conn:
            row = conn.execute("SELECT * FROM photos WHERE id = ?", (photo_id,)).fetchone()
        return self._row_to_record(row) if row is not None else None

    def _db_list_photos(
        self,
        status: Optional[str],
        limit: int,
        offset: int,
    ) -> List[PhotoRecord]:
        with self._connect_db() as conn:
            if status is not None:
                rows = conn.execute(
                    """
                    SELECT * FROM photos
                    WHERE status = ?
                    ORDER BY uploaded_at DESC
                    LIMIT ? OFFSET ?
                    """,
                    (status, limit, offset),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM photos
                    ORDER BY uploaded_at DESC
                    LIMIT ? OFFSET ?
                    """,
                    (limit, offset),
                ).fetchall()
        return [self._row_to_record(row) for row in rows]

    @staticmethod
    def _delete_file(path: Path) -> None:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            logger.exception("Failed to remove orphan upload file %s", path)

    def _snapshot_locked(self, now: datetime) -> FeedStateSnapshot:
        return FeedStateSnapshot(
            current_photo=self._active,
            queue_length=len(self._queue),
            server_time=now,
        )

    def _broadcast_locked(self, snapshot: FeedStateSnapshot) -> None:
        for subscriber_queue in list(self._subscribers):
            if subscriber_queue.full():
                try:
                    subscriber_queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                subscriber_queue.put_nowait(snapshot)
            except asyncio.QueueFull:
                pass

    def _archive_active_and_promote_sync(
        self,
        now: datetime,
    ) -> Tuple[Optional[PhotoRecord], Optional[PhotoRecord]]:
        archived_record: Optional[PhotoRecord] = None
        if self._active is not None:
            archived_record = replace(self._active, status="ARCHIVED", archived_at=now)

        activated_record: Optional[PhotoRecord] = None
        if self._queue:
            nxt = self._queue.popleft()
            activated_record = replace(
                nxt,
                status="ACTIVE",
                activated_at=now,
                expires_at=now + timedelta(seconds=nxt.ttl_seconds),
            )

        self._active = activated_record
        self._db_apply_transition(archived_record, activated_record)
        return archived_record, activated_record

    def _advance_if_expired_sync(self, now: datetime) -> bool:
        """Archive the active photo if its display TTL elapsed and promote the next queued photo."""
        if self._active is None or self._active.expires_at is None:
            return False
        if now < self._active.expires_at:
            return False

        self._archive_active_and_promote_sync(now)
        return True

    async def _expiration_loop(self) -> None:
        """Sleep precisely until the active photo's frontend display TTL expires, then rotate."""
        while not self._stopped:
            delay: Optional[float] = None

            async with self._get_lock():
                self._get_wakeup().clear()
                now = utc_now()
                if self._advance_if_expired_sync(now):
                    self._broadcast_locked(self._snapshot_locked(now))
                if self._active is not None and self._active.expires_at is not None:
                    delay = max(0.0, (self._active.expires_at - now).total_seconds())

            try:
                if delay is None:
                    await self._get_wakeup().wait()
                else:
                    # Cap individual waits to 1 hour so multi-day timers stay resilient across system sleep/clock drift
                    await asyncio.wait_for(self._get_wakeup().wait(), timeout=min(delay, 3600.0))
            except asyncio.TimeoutError:
                pass

    async def upload_photo(
        self,
        *,
        data: bytes,
        filename: str,
        mime_type: str,
        extension: str,
        caption: Optional[str] = None,
        author: Optional[str] = None,
        ttl_seconds: Optional[int] = None,
    ) -> Tuple[PhotoRecord, int, FeedStateSnapshot]:
        """Persist an uploaded photo on disk and in SQLite, then activate or queue for display."""
        effective_ttl = self._settings.default_ttl_seconds if ttl_seconds is None else ttl_seconds
        if effective_ttl < self._settings.min_ttl_seconds or effective_ttl > self._settings.max_ttl_seconds:
            raise ValueError(
                f"ttlSeconds must be between {self._settings.min_ttl_seconds} "
                f"and {self._settings.max_ttl_seconds}."
            )

        clean_caption = caption.strip() if caption and caption.strip() else None
        clean_author = author.strip() if author and author.strip() else None

        photo_id = uuid4().hex
        file_path = self._settings.media_dir / f"{photo_id}{extension}"

        await asyncio.to_thread(self._settings.media_dir.mkdir, parents=True, exist_ok=True)
        await asyncio.to_thread(file_path.write_bytes, data)

        try:
            async with self._get_lock():
                now = utc_now()
                self._advance_if_expired_sync(now)

                if self._active is not None and len(self._queue) >= self._settings.max_queue_size:
                    raise QueueFullError(
                        f"Display queue is full (max {self._settings.max_queue_size} queued photos)."
                    )

                if self._active is None:
                    record = PhotoRecord(
                        id=photo_id,
                        filename=filename,
                        mime_type=mime_type,
                        size_bytes=len(data),
                        file_path=file_path,
                        caption=clean_caption,
                        author=clean_author,
                        status="ACTIVE",
                        ttl_seconds=effective_ttl,
                        uploaded_at=now,
                        activated_at=now,
                        expires_at=now + timedelta(seconds=effective_ttl),
                    )
                    queue_order = 0
                    self._active = record
                    queue_position = 0
                else:
                    record = PhotoRecord(
                        id=photo_id,
                        filename=filename,
                        mime_type=mime_type,
                        size_bytes=len(data),
                        file_path=file_path,
                        caption=clean_caption,
                        author=clean_author,
                        status="QUEUED",
                        ttl_seconds=effective_ttl,
                        uploaded_at=now,
                    )
                    queue_order = self._next_queue_order
                    self._next_queue_order += 1
                    self._queue.append(record)
                    queue_position = len(self._queue)

                self._db_insert_photo(record, queue_order)
                snapshot = self._snapshot_locked(now)
                self._broadcast_locked(snapshot)
                self._get_wakeup().set()
        except Exception:
            await asyncio.to_thread(self._delete_file, file_path)
            raise

        return record, queue_position, snapshot

    async def dismiss_photo(self, photo_id: str) -> FeedStateSnapshot:
        """Archive the currently active photo (keeping it stored) and promote the next queued photo."""
        async with self._get_lock():
            now = utc_now()
            expired = self._advance_if_expired_sync(now)
            if self._active is None or self._active.id != photo_id:
                if expired:
                    self._broadcast_locked(self._snapshot_locked(now))
                    self._get_wakeup().set()
                raise PhotoNotActiveError(f"Photo '{photo_id}' is not currently active.")

            self._archive_active_and_promote_sync(now)
            snapshot = self._snapshot_locked(now)
            self._broadcast_locked(snapshot)
            self._get_wakeup().set()

        return snapshot

    async def get_feed_state(self) -> FeedStateSnapshot:
        """Return the current frontend feed state after checking for TTL expiration."""
        async with self._get_lock():
            now = utc_now()
            if self._advance_if_expired_sync(now):
                snapshot = self._snapshot_locked(now)
                self._broadcast_locked(snapshot)
                self._get_wakeup().set()
            else:
                snapshot = self._snapshot_locked(now)

        return snapshot

    async def get_photo(self, photo_id: str) -> Optional[PhotoRecord]:
        """Look up a stored photo record by ID."""
        async with self._get_lock():
            now = utc_now()
            if self._advance_if_expired_sync(now):
                self._broadcast_locked(self._snapshot_locked(now))
                self._get_wakeup().set()
            return self._db_get_photo(photo_id)

    async def list_photos(
        self,
        *,
        status: Optional[str] = None,
        limit: int = 50,
        offset: int = 0,
    ) -> List[PhotoRecord]:
        """List stored photos on the backend, optionally filtered by display status."""
        clamped_limit = max(1, min(limit, 200))
        clamped_offset = max(0, offset)
        async with self._get_lock():
            now = utc_now()
            if self._advance_if_expired_sync(now):
                self._broadcast_locked(self._snapshot_locked(now))
                self._get_wakeup().set()
            return self._db_list_photos(status, clamped_limit, clamped_offset)

    async def get_media_bytes(
        self,
        photo_id: str,
        *,
        include_archived: bool = False,
    ) -> Optional[Tuple[bytes, str]]:
        """Read image bytes for an ACTIVE photo, or ARCHIVED photo when authorized."""
        result_path: Optional[Path] = None
        result_mime: Optional[str] = None
        allowed_statuses = {"ACTIVE", "ARCHIVED"} if include_archived else {"ACTIVE"}

        async with self._get_lock():
            now = utc_now()
            if self._advance_if_expired_sync(now):
                self._broadcast_locked(self._snapshot_locked(now))
                self._get_wakeup().set()

            if self._active is not None and self._active.id == photo_id:
                result_path = self._active.file_path
                result_mime = self._active.mime_type
            elif include_archived:
                record = self._db_get_photo(photo_id)
                if record is not None and record.status in allowed_statuses:
                    result_path = record.file_path
                    result_mime = record.mime_type

        if result_path is None or result_mime is None:
            return None

        try:
            data = await asyncio.to_thread(result_path.read_bytes)
        except FileNotFoundError:
            return None
        return data, result_mime

    async def subscribe_feed(self) -> AsyncGenerator[FeedStateSnapshot, None]:
        """Yield the current feed snapshot immediately, then stream every display transition."""
        sub_queue: asyncio.Queue = asyncio.Queue(maxsize=64)

        async with self._get_lock():
            now = utc_now()
            if self._advance_if_expired_sync(now):
                initial_snapshot = self._snapshot_locked(now)
                self._broadcast_locked(initial_snapshot)
                self._get_wakeup().set()
            else:
                initial_snapshot = self._snapshot_locked(now)
            self._subscribers.add(sub_queue)

        try:
            yield initial_snapshot
            while not self._stopped:
                snapshot = await sub_queue.get()
                yield snapshot
        finally:
            async with self._get_lock():
                self._subscribers.discard(sub_queue)
