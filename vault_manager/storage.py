"""Persistent release data, original bytes and operation journal."""

from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from .package import VaultError, raw_hash

OPERATIONS = """
CREATE TABLE IF NOT EXISTS operations(
    id TEXT PRIMARY KEY, kind TEXT NOT NULL, status TEXT NOT NULL,
    source INTEGER REFERENCES releases(id),
    target_version TEXT NOT NULL, package TEXT, started TEXT NOT NULL,
    finished TEXT, error TEXT
);
"""
ACTIVE_OPERATION_INDEX = """
CREATE UNIQUE INDEX IF NOT EXISTS one_active_operation ON operations((1)) WHERE status = 'active';
"""
SCHEMA = f"""
CREATE TABLE IF NOT EXISTS releases(
    id INTEGER PRIMARY KEY, version TEXT NOT NULL, published TEXT,
    installed TEXT NOT NULL, parent INTEGER REFERENCES releases(id),
    package TEXT, operation TEXT
);
CREATE TABLE IF NOT EXISTS current_release(
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    release INTEGER NOT NULL REFERENCES releases(id)
);
CREATE TABLE IF NOT EXISTS blobs(hash TEXT PRIMARY KEY, content BLOB NOT NULL);
CREATE TABLE IF NOT EXISTS snapshots(
    release INTEGER NOT NULL REFERENCES releases(id), path TEXT NOT NULL,
    blob TEXT NOT NULL REFERENCES blobs(hash), normalized TEXT NOT NULL,
    PRIMARY KEY(release, path)
);
CREATE TABLE IF NOT EXISTS packages(
    fingerprint TEXT PRIMARY KEY, package_id TEXT UNIQUE, manifest TEXT NOT NULL,
    source TEXT NOT NULL, imported TEXT NOT NULL
);
{OPERATIONS}
{ACTIVE_OPERATION_INDEX}
CREATE TABLE IF NOT EXISTS supplement_packages(
    fingerprint TEXT PRIMARY KEY, entries TEXT NOT NULL, source TEXT NOT NULL, imported TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS supplement_runs(
    operation TEXT PRIMARY KEY REFERENCES operations(id),
    rolled_back_by TEXT REFERENCES operations(id)
);
CREATE TABLE IF NOT EXISTS journal(
    operation TEXT NOT NULL REFERENCES operations(id), seq INTEGER NOT NULL,
    path TEXT NOT NULL, before TEXT REFERENCES blobs(hash), after TEXT REFERENCES blobs(hash),
    decision TEXT NOT NULL, state TEXT NOT NULL, temp TEXT,
    PRIMARY KEY(operation, seq)
);
CREATE TABLE IF NOT EXISTS directories(
    operation TEXT NOT NULL REFERENCES operations(id), path TEXT NOT NULL,
    PRIMARY KEY(operation, path)
);
CREATE TABLE IF NOT EXISTS audit(
    id INTEGER PRIMARY KEY, timestamp TEXT NOT NULL, event TEXT NOT NULL,
    detail TEXT NOT NULL
);
"""


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def default_home() -> Path:
    return Path(os.environ.get("LOCALAPPDATA") or Path.home() / ".local" / "share") / "ObsidianVaultManager"


@contextmanager
def process_lock(path: Path):
    with path.open("a+b") as stream:
        stream.seek(0)
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise VaultError("此知识库正在由另一个管理器进程操作。") from exc
        yield


def migrate_operation_source(db):
    """Allow a journaled knowledge import even when no release was initialized."""
    if not any(row["name"] == "source" and row["notnull"] for row in db.execute("PRAGMA table_info(operations)")):
        return
    db.execute("PRAGMA foreign_keys = OFF")
    try:
        with db:
            db.executescript(
                "BEGIN IMMEDIATE;"
                + OPERATIONS.replace("EXISTS operations(", "EXISTS operations_new(")
                + "INSERT INTO operations_new SELECT * FROM operations ORDER BY rowid;"
                + "DROP TABLE operations;"
                + "ALTER TABLE operations_new RENAME TO operations;"
                + ACTIVE_OPERATION_INDEX
            )
            if db.execute("PRAGMA foreign_key_check").fetchone():
                raise sqlite3.IntegrityError("操作日志迁移后的外键校验失败。")
    finally:
        db.execute("PRAGMA foreign_keys = ON")


@contextmanager
def connect(path: Path):
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    try:
        db.execute("PRAGMA foreign_keys = ON")
        db.execute("PRAGMA synchronous = FULL")
        db.executescript(SCHEMA)
        migrate_operation_source(db)
        yield db
    finally:
        db.close()


def save_blob(db, data: bytes) -> str:
    digest = raw_hash(data)
    db.execute("INSERT OR IGNORE INTO blobs VALUES (?, ?)", (digest, data))
    return digest


def read_blob(db, digest: str | None) -> bytes | None:
    if digest is None:
        return None
    row = db.execute("SELECT content FROM blobs WHERE hash = ?", (digest,)).fetchone()
    if row is None or raw_hash(row["content"]) != digest:
        raise VaultError(f"本地备份或发布快照校验失败：{digest}")
    return row["content"]


def audit(db, event: str, detail: str) -> None:
    db.execute("INSERT INTO audit (timestamp, event, detail) VALUES (?, ?, ?)", (now(), event, detail))
