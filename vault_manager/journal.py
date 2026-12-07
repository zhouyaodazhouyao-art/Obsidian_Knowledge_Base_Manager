"""Recoverable transactions over files and the SQLite version pointer."""

from __future__ import annotations

from uuid import uuid4

from .filesystem import (
    check_entry, checked_path, digest, ensure_parents, read_file, read_vault,
    remove_if_empty, replace_file, sync_directory,
)
from .package import VaultError
from .storage import audit, now, read_blob


def active_operation(db):
    return db.execute("SELECT * FROM operations WHERE status = 'active'").fetchone()


def files_for(db, operation: str, *, reverse: bool = False):
    order = "DESC" if reverse else "ASC"
    return db.execute(f"SELECT * FROM journal WHERE operation = ? ORDER BY seq {order}", (operation,)).fetchall()


def add_operation(db, kind, source, target, package, files):
    operation = uuid4().hex
    db.execute(
        "INSERT INTO operations (id, kind, status, source, target_version, package, started) "
        "VALUES (?, ?, 'active', ?, ?, ?, ?)",
        (operation, kind, source, target, package, now()),
    )
    db.executemany(
        "INSERT INTO journal (operation, seq, path, before, after, decision, state) "
        "VALUES (?, ?, ?, ?, ?, ?, 'pending')",
        ((operation, i, *record) for i, record in enumerate(files)),
    )
    audit(db, f"{kind}_started", f"{operation} → {target}")
    return operation


def mark(db, row, state, temp=None):
    with db:
        db.execute(
            "UPDATE journal SET state = ?, temp = ? WHERE operation = ? AND seq = ?",
            (state, temp, row["operation"], row["seq"]),
        )


def record_directory(db, operation, path):
    with db:
        db.execute("INSERT OR IGNORE INTO directories VALUES (?, ?)", (operation, path))


def cleanup_directories(db, vault, operation):
    paths = db.execute(
        "SELECT path FROM directories WHERE operation = ? ORDER BY length(path) DESC", (operation,),
    ).fetchall()
    for row in paths:
        with checked_path(vault, row["path"]) as path:
            if path is not None:
                remove_if_empty(path)


def clear_temp(path, name):
    if name is None:
        return
    temp = path.with_name(name)
    try:
        check_entry(temp, directory=False)
        temp.unlink()
        sync_directory(temp.parent)
    except FileNotFoundError:
        pass


def write_row(db, vault, row, *, restoring=False):
    before, after = ("after", "before") if restoring else ("before", "after")
    expected, target = row[before], row[after]
    state = "restoring" if restoring else "writing"
    finished = "restored" if restoring else "written"
    if expected == target and not restoring:
        mark(db, row, "skipped")
        return
    if restoring:
        with checked_path(vault, row["path"]) as path:
            if path is not None:
                clear_temp(path, row["temp"])
                current = digest(read_file(path))
            else:
                current = None
        if current == target:
            mark(db, row, finished)
            return
        if current != expected:
            raise VaultError(f"恢复前文件已发生个人修改：{row['path']}")
    name = f".ovm-{uuid4().hex}.tmp" if target is not None else None
    mark(db, row, state, name)
    data = read_blob(db, target)
    if data is not None:
        ensure_parents(vault, row["path"], lambda p: record_directory(db, row["operation"], p)
                       if not restoring else None)
    with checked_path(vault, row["path"]) as path:
        if path is None:
            raise VaultError(f"文件的父目录已变化：{row['path']}")
        replace_file(path, path.with_name(name) if name else None, data, expected)
    mark(db, row, finished)


def recover(db, vault, operation, *, error=None):
    identifier = operation["id"]
    touched = [
        row for row in files_for(db, identifier, reverse=True)
        if row["state"] in {"writing", "written", "restoring"}
    ]
    blocked = []
    for row in touched:
        try:
            actual = digest(read_vault(vault, row["path"]))
            if actual not in (row["before"], row["after"]):
                blocked.append(row["path"])
        except (OSError, VaultError):
            blocked.append(row["path"])
    if blocked:
        raise VaultError("下列文件已被改动或无法安全访问，恢复暂停：\n" + "\n".join(blocked))
    for row in touched:
        write_row(db, vault, row, restoring=True)
    cleanup_directories(db, vault, identifier)
    with db:
        db.execute(
            "UPDATE operations SET status = ?, finished = ?, error = ? WHERE id = ?",
            ("failed" if error else "recovered", now(), error, identifier),
        )
        audit(db, "operation_restored", f"{identifier} {error or '已撤销中断的操作'}")
    return identifier


def execute(db, vault, operation, commit):
    rows = files_for(db, operation)
    try:
        for row in rows:
            write_row(db, vault, row)
        for row in rows:
            if digest(read_vault(vault, row["path"])) != row["after"]:
                raise VaultError(f"完成校验失败，文件已变化：{row['path']}")
        with db:
            commit()
            db.execute("UPDATE operations SET status = 'success', finished = ? WHERE id = ?", (now(), operation))
            audit(db, "operation_committed", operation)
    except Exception as exc:
        pending = active_operation(db)
        if pending is None:
            raise
        try:
            recover(db, vault, pending, error=str(exc))
        except (OSError, VaultError) as recovery_error:
            with db:
                audit(db, "recovery_blocked", f"{operation} {recovery_error}")
            raise VaultError(f"操作失败：{exc}\n{recovery_error}") from recovery_error
        raise VaultError(f"操作失败，已恢复写入前的文件：{exc}") from exc
