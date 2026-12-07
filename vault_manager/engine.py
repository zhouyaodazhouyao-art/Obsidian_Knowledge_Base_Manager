"""Initialization, preview, conflict decisions, installation and rollback."""

from __future__ import annotations

import difflib
import json
import os
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path

from . import journal, supplement
from .filesystem import check_entry, digest, guard_directory, guard_root, read_vault
from .package import (
    MAX_FILE, Entry, Package, VaultError, baseline_files, load_package, manifest_in_zip, path_key,
    raw_hash, register_path, release_hash, validate_path, validate_version, validated_zip, version_label,
)
from .storage import audit, connect, default_home, now, process_lock, read_blob, save_blob

LABELS = {
    "new": "新增",
    "update": "更新",
    "current": "已是最新",
    "conflict": "本地修改冲突",
    "missing": "文件缺失",
    "invalid": "校验失败",
    "local_only": "仅本地存在",
}
CONFLICTS = {"conflict", "missing"}


@dataclass(frozen=True)
class Change:
    path: str
    status: str
    local_hash: str | None = None
    detail: str = ""


@dataclass(frozen=True)
class Preview:
    fingerprint: str
    package: Package
    changes: tuple[Change, ...]
    duplicate: bool = False


@dataclass(frozen=True)
class Decision:
    action: str
    merged: bytes | None = None


def published_rows(db, release):
    return db.execute("SELECT * FROM snapshots WHERE release = ? ORDER BY path", (release,)).fetchall()


def current_release(db):
    return db.execute("SELECT r.* FROM current_release c JOIN releases r ON c.release = r.id").fetchone()


def require_release(db):
    release = current_release(db)
    if release is None:
        raise VaultError("请先导入完整 ZIP 建立发布基线。")
    return release


def latest_rollback(db, release):
    previous = release["operation"] if release else None
    return db.execute(
        "SELECT o.* FROM operations o WHERE o.id = ? OR EXISTS "
        "(SELECT 1 FROM supplement_runs s WHERE s.operation = o.id AND s.rolled_back_by IS NULL) "
        "ORDER BY o.rowid DESC LIMIT 1", (previous,),
    ).fetchone()


def local_names(root: Path, prefix=""):
    directory = root / prefix
    with guard_directory(directory), os.scandir(directory) as entries:
        for entry in entries:
            path = f"{prefix}/{entry.name}" if prefix else entry.name
            try:
                validate_path(path)
                info = entry.stat(follow_symlinks=False)
                if entry.is_symlink() or getattr(info, "st_file_attributes", 0) & 0x400:
                    yield Change(path, "invalid", detail="未访问链接或重解析点")
                elif entry.is_dir(follow_symlinks=False):
                    yield from local_names(root, path)
                elif entry.is_file(follow_symlinks=False):
                    yield Change(path, "local_only")
            except (OSError, VaultError):
                continue


def unified_diff(path: str, local: bytes | None, incoming: bytes | None) -> str:
    try:
        left, right = ((data or b"").decode("utf-8-sig").replace("\r\n", "\n").splitlines()
                       for data in (local, incoming))
    except UnicodeError:
        return "此文件无法作为 UTF-8 文本显示。"
    lines = difflib.unified_diff(left, right, f"本地/{path}", f"发布/{path}", lineterm="")
    return "\n".join(lines) or "文本行相同。"


class Manager:
    def __init__(self, vault: str | Path, data_home: str | Path | None = None):
        selected = Path(os.path.abspath(vault))
        with guard_root(selected):
            self.vault = selected.resolve(strict=True)
        home = Path(os.path.abspath(data_home or default_home()))
        if home.is_relative_to(self.vault) or self.vault.is_relative_to(home):
            raise VaultError("知识库和管理器数据目录须彼此独立。")
        key = raw_hash(path_key(str(self.vault)).encode("utf-8"))
        self.state = home / key
        self.database = self.state / "vault.sqlite3"

    @contextmanager
    def _session(self, *, recover_pending=True):
        with guard_root(self.vault):
            existing = next(path for path in (self.state, *self.state.parents) if path.exists())
            with guard_root(existing):
                self.state.mkdir(parents=True, exist_ok=True)
            with guard_root(self.state):
                lock = self.state / "vault.lock"
                for path in (self.database, lock, self.state / "vault.sqlite3-journal"):
                    try:
                        check_entry(path, directory=False)
                    except FileNotFoundError:
                        pass
                with process_lock(lock), connect(self.database) as db:
                    pending = journal.active_operation(db)
                    if pending is not None and recover_pending:
                        self._recover(db, pending)
                    yield db

    def _recover(self, db, pending):
        try:
            return journal.recover(db, self.vault, pending)
        except (VaultError, OSError) as exc:
            with db:
                audit(db, "recovery_blocked", f"{pending['id']} {exc}")
            raise

    def recover(self) -> str | None:
        with self._session(recover_pending=False) as db:
            pending = journal.active_operation(db)
            return self._recover(db, pending) if pending else None

    def status(self) -> dict:
        with self._session(recover_pending=False) as db:
            release, pending = current_release(db), journal.active_operation(db)
            return {
                "vault": str(self.vault), "database": str(self.database),
                "release": dict(release) if release else None,
                "pending": dict(pending) if pending else None,
                "can_rollback": latest_rollback(db, release) is not None,
            }

    def initialize(self, source: str | Path, version: str, *, prefix: str | None = None,
                   published_at: str | None = None) -> tuple[Change, ...]:
        version = validate_version(version)
        if published_at is not None:
            validate_version(published_at)
        with self._session() as db, db:
            if current_release(db) is not None:
                raise VaultError("此知识库已建立发布基线。")
            release = db.execute(
                "INSERT INTO releases (version, published, installed) VALUES (?, ?, ?)",
                (version, published_at, now()),
            ).lastrowid
            for path, data in baseline_files(Path(source), prefix):
                db.execute(
                    "INSERT INTO snapshots VALUES (?, ?, ?, ?)",
                    (release, path, save_blob(db, data), release_hash(data)),
                )
            changes = self._compare_baseline(db, release)
            db.execute("INSERT INTO current_release VALUES (1, ?)", (release,))
            audit(db, "baseline_initialized", version)
            return changes

    def _compare_baseline(self, db, release):
        rows = published_rows(db, release)
        paths = {path_key(row["path"]) for row in rows}
        changes = []
        for row in rows:
            path = row["path"]
            try:
                data = read_vault(self.vault, path)
                if data is None:
                    status = "missing"
                else:
                    status = "current" if release_hash(data) == row["normalized"] else "conflict"
                changes.append(Change(path, status, digest(data)))
            except (OSError, VaultError) as exc:
                changes.append(Change(path, "invalid", detail=str(exc)))
        changes.extend(change for change in local_names(self.vault) if path_key(change.path) not in paths)
        return tuple(changes)

    def compare_baseline(self) -> tuple[Change, ...]:
        with self._session() as db:
            return self._compare_baseline(db, require_release(db)["id"])

    def read_snapshot(self, path: str, release_id: int | None = None) -> bytes | None:
        validate_path(path)
        with self._session() as db:
            return self._snapshot_data(db, release_id or require_release(db)["id"], path)

    def _snapshot_data(self, db, release, path):
        row = db.execute("SELECT blob FROM snapshots WHERE release = ? AND path = ?", (release, path)).fetchone()
        return read_blob(db, row["blob"]) if row else None

    def _check_version(self, db, package):
        release = require_release(db)
        current = version_label(release["version"])
        target = version_label(package.version)
        if current == target:
            raise VaultError(f"目标版本已经安装：{package.version}")
        if current != version_label(package.base):
            raise VaultError(f"基础版本不匹配：当前 {release['version']}，增量包要求 {package.base}")
        previous = db.execute("SELECT version FROM releases WHERE package IS NULL OR package != ?",
                              (package.fingerprint,))
        if any(version_label(row["version"]) == target for row in previous):
            raise VaultError(f"目标版本已被另一个发布包使用：{package.version}")
        return release

    def import_zip(self, source: str | Path) -> Preview | supplement.SupplementPreview:
        source = Path(source)
        with validated_zip(source) as (archive, files):
            manifest = manifest_in_zip(archive, files, required=False)
            if manifest is None or manifest[1].get("base") is None:
                with self._session() as db, db:
                    entries = supplement.load_inputs(archive, files, manifest, db)
                    encoded = supplement.source_json(entries)
                    fingerprint = raw_hash(encoded.encode("utf-8"))
                    db.execute(
                        "INSERT OR IGNORE INTO supplement_packages VALUES (?, ?, ?, ?)",
                        (fingerprint, encoded, source.name, now()),
                    )
                    audit(db, "supplement_imported", fingerprint)
                    return self._supplement_preview(db, fingerprint, source.name, entries)
        return self.import_package(source)

    def _supplement_preview(self, db, fingerprint, source, entries):
        paths = (
            change.path for change in local_names(self.vault)
            if change.status == "local_only" and change.path.lower().endswith(".md")
        )
        return supplement.preview(db, self.vault, fingerprint, source, entries, paths)

    def supplement_preview(self, fingerprint: str) -> supplement.SupplementPreview:
        with self._session() as db:
            source, entries = supplement.load_staged(db, fingerprint)
            return self._supplement_preview(db, fingerprint, source, entries)

    def apply_supplement(self, preview: supplement.SupplementPreview,
                         decisions: dict[int, supplement.Review] | None = None) -> str:
        with self._session() as db:
            source, entries = supplement.load_staged(db, preview.fingerprint)
            checked = self._supplement_preview(db, preview.fingerprint, source, entries)
            if checked.token != preview.token:
                raise VaultError("预览后的知识点对比或目标笔记已变化，请重新预览。")
            release = current_release(db)
            with db:
                files = supplement.file_changes(db, self.vault, checked, decisions or {})
                operation = journal.add_operation(
                    db, "supplement", release["id"] if release else None,
                    release["version"] if release else "—", checked.fingerprint, files,
                )

            def commit():
                db.execute("INSERT INTO supplement_runs (operation) VALUES (?)", (operation,))

            journal.execute(db, self.vault, operation, commit)
            return operation

    def import_package(self, source: str | Path) -> Preview:
        with self._session() as db:
            try:
                with db:
                    package = load_package(Path(source), lambda data: save_blob(db, data))
                    release = self._check_version(db, package)
                    fingerprint = package.fingerprint
                    matched = db.execute(
                        "SELECT 1 FROM packages WHERE fingerprint = ?", (fingerprint,),
                    ).fetchone()
                    if package.package_id:
                        other = db.execute(
                            "SELECT 1 FROM packages WHERE package_id = ? AND fingerprint != ?",
                            (package.package_id, fingerprint),
                        ).fetchone()
                        if other:
                            raise VaultError(f"package_id 已用于另一个增量包：{package.package_id}")
                    db.execute(
                        "INSERT OR IGNORE INTO packages VALUES (?, ?, ?, ?, ?)",
                        (fingerprint, package.package_id, json.dumps(asdict(package), ensure_ascii=False),
                         Path(source).name, now()),
                    )
                    audit(db, "package_reopened" if matched else "package_imported", fingerprint)
                    return self._preview(db, release, package, duplicate=matched is not None)
            except VaultError as exc:
                with db:
                    audit(db, "package_rejected", str(exc))
                raise

    def _load_import(self, db, fingerprint):
        row = db.execute("SELECT manifest FROM packages WHERE fingerprint = ?", (fingerprint,)).fetchone()
        if row is None:
            raise VaultError("找不到已导入的增量包。")
        fields = json.loads(row["manifest"])
        fields["entries"] = tuple(Entry(**entry) for entry in fields["entries"])
        return Package(**fields)

    def preview(self, fingerprint: str) -> Preview:
        with self._session() as db:
            package = self._load_import(db, fingerprint)
            return self._preview(db, self._check_version(db, package), package)

    def _preview(self, db, release, package, *, duplicate=False):
        base = {row["path"]: row for row in published_rows(db, release["id"])}
        index = {}
        for path in base:
            register_path(index, path, False)
        changes = []
        for entry in package.entries:
            path = entry.path
            try:
                register_path(index, path, False)
                original = base[path]["normalized"] if path in base else None
                if original != entry.before:
                    raise VaultError("Manifest 中的 before 与发布基线不一致。")
                data = read_vault(self.vault, path)
                if data is None:
                    status = "new" if entry.before is None else "missing"
                else:
                    normalized = release_hash(data)
                    if normalized == entry.after:
                        status = "current"
                    elif normalized == entry.before:
                        status = "update"
                    else:
                        status = "conflict"
                changes.append(Change(path, status, digest(data)))
            except (VaultError, OSError) as exc:
                changes.append(Change(path, "invalid", detail=str(exc)))
        return Preview(package.fingerprint, package, tuple(changes), duplicate)

    def comparison(self, fingerprint: str, path: str):
        with self._session() as db:
            package = self._load_import(db, fingerprint)
            release = self._check_version(db, package)
            entry = next((entry for entry in package.entries if entry.path == path), None)
            if entry is None:
                raise VaultError("文件不在此增量包清单中。")
            return (
                self._snapshot_data(db, release["id"], path),
                read_vault(self.vault, path),
                read_blob(db, entry.blob),
            )

    def baseline_comparison(self, path: str):
        with self._session() as db:
            return read_vault(self.vault, path), self._snapshot_data(db, require_release(db)["id"], path)

    def apply(self, preview: Preview, decisions: dict[str, Decision] | None = None, *, allow_jump=False) -> str:
        decisions = decisions or {}
        with self._session() as db:
            package = self._load_import(db, preview.fingerprint)
            release = self._check_version(db, package)
            checked = self._preview(db, release, package)
            if preview.changes != checked.changes:
                raise VaultError("预览后文件已变化，请刷新预览并重新确认。")
            if package.version_gap and not allow_jump:
                raise VaultError("检测到版本跳跃，请先确认。")
            if set(decisions) - {c.path for c in checked.changes if c.status in CONFLICTS}:
                raise VaultError("冲突处理项与当前预览不一致。")
            with db:
                files = []
                for change, entry in zip(checked.changes, package.entries, strict=True):
                    if change.status == "invalid":
                        raise VaultError(f"校验失败：{change.path}，{change.detail}")
                    data = read_vault(self.vault, change.path)
                    if digest(data) != change.local_hash:
                        raise VaultError(f"备份前文件已变化，请重新预览：{change.path}")
                    before = save_blob(db, data) if data is not None else None
                    if change.status in CONFLICTS:
                        decision = decisions.get(change.path)
                        if decision is None:
                            raise VaultError(f"存在未解决的冲突：{change.path}")
                        action = decision.action
                        if action == "keep":
                            after = before
                        elif action == "incoming":
                            after = entry.blob
                        elif action == "merge" and isinstance(decision.merged, bytes) and len(decision.merged) <= MAX_FILE:
                            after = save_blob(db, decision.merged)
                        else:
                            raise VaultError(f"冲突处理无效：{change.path}")
                    else:
                        action = change.status
                        after = before if change.status == "current" else entry.blob
                    files.append((change.path, before, after, action))
                operation = journal.add_operation(db, "update", release["id"], package.version,
                                                  checked.fingerprint, files)
            def commit():
                release_id = db.execute(
                    "INSERT INTO releases (version, published, installed, parent, package, operation) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (package.version, package.published_at, now(), release["id"], checked.fingerprint, operation),
                ).lastrowid
                db.execute(
                    "INSERT INTO snapshots SELECT ?, path, blob, normalized FROM snapshots WHERE release = ?",
                    (release_id, release["id"]),
                )
                db.executemany(
                    "INSERT INTO snapshots VALUES (?, ?, ?, ?) ON CONFLICT (release, path) "
                    "DO UPDATE SET blob = excluded.blob, normalized = excluded.normalized",
                    ((release_id, entry.path, entry.blob, entry.after) for entry in package.entries),
                )
                db.execute("UPDATE current_release SET release = ?", (release_id,))

            journal.execute(db, self.vault, operation, commit)
            return operation

    def rollback(self) -> str:
        with self._session() as db:
            release = current_release(db)
            previous = latest_rollback(db, release)
            if previous is None:
                raise VaultError("没有可回滚的更新或知识补充。")
            parent = None
            if previous["kind"] == "update":
                parent = db.execute("SELECT * FROM releases WHERE id = ?", (release["parent"],)).fetchone()
            files, changed = [], []
            for row in journal.files_for(db, previous["id"]):
                if row["before"] == row["after"]:
                    continue
                try:
                    if digest(read_vault(self.vault, row["path"])) != row["after"]:
                        changed.append(row["path"])
                except (OSError, VaultError):
                    changed.append(row["path"])
                files.append((row["path"], row["after"], row["before"], "rollback"))
            if changed:
                with db:
                    audit(db, "rollback_blocked", "\n".join(changed))
                raise VaultError("回滚已停止，下列文件在更新后被修改、缺失或无法安全访问：\n" + "\n".join(changed))
            with db:
                target_version = parent["version"] if parent else (release["version"] if release else "—")
                operation = journal.add_operation(db, "rollback", release["id"] if release else None,
                                                  target_version, previous["package"], files)

            def commit():
                journal.cleanup_directories(db, self.vault, previous["id"])
                if parent:
                    db.execute("UPDATE current_release SET release = ?", (parent["id"],))
                else:
                    db.execute("UPDATE supplement_runs SET rolled_back_by = ? WHERE operation = ?",
                               (operation, previous["id"]))

            journal.execute(db, self.vault, operation, commit)
            return operation

    def history(self):
        with self._session(recover_pending=False) as db:
            release = current_release(db)
            versions = [dict(row) for row in db.execute("SELECT * FROM releases ORDER BY id DESC")]
            for version in versions:
                version["current"] = release is not None and version["id"] == release["id"]
                version["file_count"] = db.execute(
                    "SELECT count(*) FROM snapshots WHERE release = ?", (version["id"],),
                ).fetchone()[0]
            operations = [dict(row) for row in db.execute("SELECT * FROM operations ORDER BY rowid DESC")]
            for operation in operations:
                operation["backup"] = str(self.database)
                operation["files"] = [dict(row) for row in journal.files_for(db, operation["id"])]
            return {"versions": versions, "operations": operations}

    def read_backup(self, operation: str, path: str) -> bytes | None:
        validate_path(path)
        with self._session(recover_pending=False) as db:
            row = db.execute("SELECT before FROM journal WHERE operation = ? AND path = ?", (operation, path)).fetchone()
            if row is None:
                raise VaultError("找不到该次操作中的文件。")
            return read_blob(db, row["before"])

    def logs(self, limit=200):
        with self._session(recover_pending=False) as db:
            return [dict(row) for row in db.execute("SELECT * FROM audit ORDER BY id DESC LIMIT ?", (limit,))]
