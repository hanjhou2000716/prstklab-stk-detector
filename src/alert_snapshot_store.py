"""Persistent, per-notification snapshot lifecycle."""

import hashlib
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from src.alert_archive import AlertArchiveError

LIFETIME_SECONDS = 24 * 60 * 60


class AlertSnapshotStore:
    def __init__(self, path: Path):
        self.path = path
        with self._connect() as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS alert_snapshot (
                    key TEXT PRIMARY KEY,
                    digest TEXT NOT NULL,
                    html BLOB,
                    expires_at INTEGER NOT NULL,
                    sent_at INTEGER
                )
            """)

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self.path)
        try:
            db.execute("PRAGMA secure_delete = ON")
            with db:
                yield db
        finally:
            db.close()

    def stage(self, key: str, html: bytes, *, deadline: int, now: int) -> None:
        """Store verified HTML before sending and expire abandoned preparations."""
        if deadline <= now:
            raise AlertArchiveError("snapshot_publish_deadline_expired")
        digest = hashlib.sha256(html).hexdigest()
        with self._connect() as db:
            db.execute(
                "INSERT OR IGNORE INTO alert_snapshot VALUES (?, ?, ?, ?, NULL)",
                (key, digest, html, deadline),
            )
            row = db.execute(
                "SELECT digest, html, expires_at FROM alert_snapshot WHERE key = ?", (key,),
            ).fetchone()
            if row is None or row[0] != digest or row[1] is None or row[2] <= now:
                raise AlertArchiveError("snapshot_publication_conflict")

    def confirm_sent(self, key: str, *, sent_at: int) -> None:
        """Record the first verified provider timestamp exactly once."""
        with self._connect() as db:
            db.execute(
                """UPDATE alert_snapshot SET sent_at = ?, expires_at = ?
                   WHERE key = ? AND sent_at IS NULL AND html IS NOT NULL AND expires_at > ?""",
                (sent_at, sent_at + LIFETIME_SECONDS, key, sent_at),
            )
            row = db.execute("SELECT sent_at FROM alert_snapshot WHERE key = ?", (key,)).fetchone()
            if row is None or row[0] is None:
                raise AlertArchiveError("snapshot_confirmation_missing")

    def read(self, key: str, *, now: int) -> tuple[int, bytes | None]:
        with self._connect() as db:
            row = db.execute(
                "SELECT digest, html, expires_at FROM alert_snapshot WHERE key = ?", (key,),
            ).fetchone()
        if row is None:
            return 404, None
        digest, html, expires_at = row
        if now >= expires_at or html is None:
            return 410, None
        if hashlib.sha256(html).hexdigest() != digest:
            raise AlertArchiveError("snapshot_storage_digest_mismatch")
        return 200, html

    def purge(self, *, now: int) -> int:
        """Remove expired content, retaining only a tombstone to prevent resurrection."""
        with self._connect() as db:
            return db.execute(
                "UPDATE alert_snapshot SET html = NULL WHERE expires_at <= ? AND html IS NOT NULL",
                (now,),
            ).rowcount
