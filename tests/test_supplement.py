from __future__ import annotations

import json
import sqlite3

import pytest

from test_engine import A, BASE, make_package, make_zip, materialize
from vault_manager import Manager, VaultError
from vault_manager.package import release_hash
from vault_manager.storage import SCHEMA
from vault_manager.supplement import Review

EXISTING = "本地/接口.md"
OTHER = "补充/调用.md"
OLD = "# 接口\n\n请求超时后重试 3 次。\n\n服务默认使用 HTTPS。\n".encode()


@pytest.fixture
def vault(tmp_path):
    location = tmp_path / "知识库"
    materialize(location, {EXISTING: OLD})
    return Manager(location, tmp_path / "state")


def test_supplement_dedups_points_across_files_and_allows_edit_without_base(vault, tmp_path):
    bundle = make_zip(tmp_path / "知识补充.zip", {
        EXISTING: "# 接口\n\n服务默认使用 HTTPS。\n",
        OTHER: (
            "# 调用\n\n- 请求超时后重试 3 次。\n"
            "- 超时请求最多重试三次，重试间隔为 2 秒。\n"
            "- 请求超时后重试 5 次。\n"
            "- 接口需携带租户标识。\n"
        ),
        "do_not_run.py": "raise RuntimeError('never run packaged files')",
    })
    preview = vault.import_zip(bundle)
    assert [point.status for point in preview.points] == ["duplicate", "duplicate", "review", "review", "new"]
    assert preview.points[2].match.path == EXISTING
    assert preview.points[3].match.text == "请求超时后重试 3 次。"
    assert not (vault.vault / OTHER).exists()
    with pytest.raises(VaultError, match="先确认"):
        vault.apply_supplement(preview)
    identifier = vault.apply_supplement(preview, {3: Review("edit", "重试间隔为 2 秒。"), 4: Review("skip")})
    data = (vault.vault / OTHER).read_text(encoding="utf-8")
    assert data == "# 调用\n\n重试间隔为 2 秒。\n\n接口需携带租户标识。\n"
    assert (vault.vault / EXISTING).read_bytes() == OLD
    assert not (vault.vault / "do_not_run.py").exists()
    assert vault.read_backup(identifier, OTHER) is None
    assert vault.status()["release"] is None and vault.status()["can_rollback"]
    assert vault.history()["operations"][0]["kind"] == "supplement"
    vault.rollback()
    assert not (vault.vault / OTHER).exists()
    assert not vault.status()["can_rollback"]


def test_append_revalidates_and_preserves_bytes_and_version(vault, tmp_path):
    complete = make_zip(tmp_path / "full.zip", {EXISTING: OLD})
    vault.initialize(complete, "V1.1", prefix="")
    addition = "客户端需要校准系统时钟。"
    bundle = make_zip(tmp_path / "notes.zip", {EXISTING: addition})
    preview = vault.import_zip(bundle)
    changed = OLD + b"\nPersonal note.\n"
    (vault.vault / EXISTING).write_bytes(changed)
    with pytest.raises(VaultError, match="预览后"):
        vault.apply_supplement(preview)
    preview = vault.supplement_preview(preview.fingerprint)
    operation = vault.apply_supplement(preview)
    updated = (vault.vault / EXISTING).read_bytes()
    assert updated.startswith(changed) and addition.encode() in updated
    assert vault.read_snapshot(EXISTING) == OLD
    assert vault.read_backup(operation, EXISTING) == changed
    assert vault.status()["release"]["version"] == "V1.1"
    again = vault.import_zip(bundle)
    assert again.points[0].status == "duplicate"
    with pytest.raises(VaultError, match="没有需要写入"):
        vault.apply_supplement(again)
    later_edit = updated + b"personal after import"
    (vault.vault / EXISTING).write_bytes(later_edit)
    with pytest.raises(VaultError, match="回滚已停止"):
        vault.rollback()
    assert (vault.vault / EXISTING).read_bytes() == later_edit
    (vault.vault / EXISTING).write_bytes(updated)
    vault.rollback()
    assert (vault.vault / EXISTING).read_bytes() == changed
    assert vault.status()["release"]["version"] == "V1.1"


def test_manifest_without_base_checks_payload_integrity(vault, tmp_path):
    note = "默认连接采用双向认证。\r\n".encode()
    manifest = {"files": [{"path": OTHER, "after": release_hash(note)}]}
    payload = f"wrapper/payload/{OTHER}"
    bundle = make_zip(tmp_path / "manifest.zip", {
        "wrapper/manifest.json": json.dumps(manifest),
        payload: note,
    })
    assert vault.import_zip(bundle).points[0].status == "new"
    bad = make_zip(tmp_path / "hash.zip", {
        "manifest.json": json.dumps(manifest),
        f"payload/{OTHER}": b"some different text",
    })
    with pytest.raises(VaultError, match="SHA-256"):
        vault.import_zip(bad)
    unsafe = make_zip(tmp_path / "unsafe.zip", {"../evil.md": b"unsafe"})
    with pytest.raises(VaultError, match="路径"):
        vault.import_zip(unsafe)
    protected = make_zip(tmp_path / "protected.zip", {".obsidian/notes.md": b"config"})
    with pytest.raises(VaultError, match="Obsidian 配置"):
        vault.import_zip(protected)


def test_release_prefix_and_mixed_rollback_order(tmp_path):
    location = tmp_path / "Vault"
    materialize(location, BASE)
    manager = Manager(location, tmp_path / "state")
    baseline = make_zip(tmp_path / "base.zip", BASE)
    manager.initialize(baseline, "V1.1", prefix="")
    patch = make_package(tmp_path / "release.zip", base="1.1", version="1.2")
    manager.apply(manager.import_zip(patch))
    alternative = make_package(tmp_path / "other-release.zip", base="1.1", version="v1.2")
    with pytest.raises(VaultError, match="已经安装"):
        manager.import_zip(alternative)
    more = make_zip(tmp_path / "supplement.zip", {A: "检查客户端 DNS 缓存。"})
    manager.apply_supplement(manager.import_zip(more))
    manager.rollback()
    assert manager.status()["release"]["version"] == "1.2"
    assert "检查客户端".encode() not in (location / A).read_bytes()
    manager.rollback()
    assert manager.status()["release"]["version"] == "V1.1"
    assert (location / A).read_bytes() == BASE[A]
    with pytest.raises(VaultError, match="另一个发布包"):
        manager.import_zip(alternative)


def test_legacy_database_operation_and_snapshot_survive_migration(vault, tmp_path):
    vault.state.mkdir(parents=True)
    with sqlite3.connect(vault.database) as db:
        db.executescript(SCHEMA.replace("source INTEGER REFERENCES releases(id)",
                                        "source INTEGER NOT NULL REFERENCES releases(id)"))
        db.execute("INSERT INTO releases (id, version, installed) VALUES (1, 'V1.1', '2026-12-07')")
        db.execute("INSERT INTO current_release VALUES (1, 1)")
        db.execute("INSERT INTO operations (id, kind, status, source, target_version, started) "
                   "VALUES ('legacy', 'update', 'success', 1, 'V1.1', '2026-12-07')")
        db.execute("INSERT INTO journal (operation, seq, path, decision, state) "
                   "VALUES ('legacy', 0, ?, 'current', 'skipped')", (EXISTING,))
    assert vault.status()["release"]["id"] == 1
    assert vault.history()["operations"][0]["files"][0]["path"] == EXISTING
    bundle = make_zip(tmp_path / "addition.zip", {OTHER: "密钥轮换间隔为 90 天。"})
    vault.apply_supplement(vault.import_zip(bundle))
    assert vault.history()["operations"][1]["id"] == "legacy"
    with sqlite3.connect(vault.database) as db:
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
