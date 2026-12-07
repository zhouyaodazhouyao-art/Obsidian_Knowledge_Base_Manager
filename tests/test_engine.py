from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

import pytest

from vault_manager import Manager, VaultError, journal
from vault_manager.engine import Decision, unified_diff
from vault_manager.package import baseline_files, load_package, raw_hash, release_hash

A = "主题/带 空格.md"
B = "主题/另一篇.md"
C = "新 目录/新增.md"
PERSONAL = "个人笔记.md"
BEFORE = b"\xef\xbb\xbf# original\r\nline\r\n"
AFTER = b"\xef\xbb\xbf# published\r\nline\r\n"
UNCHANGED = b"# unchanged\n"
ADDITION = "# 新 增\r\n".encode()
BASE = {A: BEFORE, B: UNCHANGED}
INCOMING = {A: AFTER, C: ADDITION}


def make_zip(path, files):
    with ZipFile(path, "w", compression=ZIP_DEFLATED) as archive:
        for name, data in files.items():
            archive.writestr(name, data)
    return path


def make_package(path, *, base="V1.1", version="V1.2", before=None, after=None, wrapper="包装 目录/",
                 extras=None):
    before = before or {}
    after = after or {}
    manifest = {
        "base": base, "version": version, "module": "MaaS",
        "published_at": "2026-12-07", "files": [
            {"path": name, "before": before.get(name, release_hash(BASE[name]) if name in BASE else None),
             "after": after.get(name, release_hash(data))}
            for name, data in INCOMING.items()
        ],
    }
    return make_zip(path, {
        wrapper + "manifest.json": b"\xef\xbb\xbf" + json.dumps(manifest, ensure_ascii=False).encode(),
        **{wrapper + "payload/" + name: data for name, data in INCOMING.items()},
        wrapper + "update_vault.py": "raise RuntimeError('must never be executed')",
        **(extras or {}),
    })


def materialize(root, files):
    root.mkdir(exist_ok=True)
    for name, data in files.items():
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)


@pytest.fixture
def inputs(tmp_path):
    vault = tmp_path / "知识库 有空格"
    materialize(vault, {**BASE, A: b"# original\nline\n", PERSONAL: b"mine\n",
                        ".obsidian/config.json": b'{"local": true}'})
    complete = make_zip(tmp_path / "V1.1.zip", {
        **{f"完整 Vault/{name}": data for name, data in BASE.items()},
        "完整 Vault/.obsidian/config.json": b"release setting",
    })
    package = make_package(tmp_path / "V1.2.zip")
    manager = Manager(vault, tmp_path / "data")
    return manager, complete, package


@pytest.fixture
def setup(inputs):
    manager, complete, package = inputs
    manager.initialize(complete, "V1.1")
    return manager, package


def statuses(preview):
    return {change.path: change.status for change in preview.changes}


def version(manager):
    return manager.status()["release"]["version"]


def test_normal_update_and_release_snapshot(inputs):
    manager, complete, package = inputs
    assert {c.path: c.status for c in manager.initialize(complete, "V1.1")} == {
        A: "current", B: "current", PERSONAL: "local_only",
    }
    assert manager.read_snapshot(A) == BEFORE
    assert manager.read_snapshot(B) == UNCHANGED
    assert (manager.vault / A).read_bytes() == b"# original\nline\n"
    preview = manager.import_package(package)
    assert statuses(preview) == {A: "update", C: "new"}
    operation = manager.apply(preview)
    assert version(manager) == "V1.2"
    assert (manager.vault / A).read_bytes() == AFTER
    assert (manager.vault / C).read_bytes() == ADDITION
    assert (manager.vault / PERSONAL).read_bytes() == b"mine\n"
    assert (manager.vault / ".obsidian/config.json").read_bytes() == b'{"local": true}'
    assert (manager.vault / B).read_bytes() == UNCHANGED
    assert not (manager.vault / "update_vault.py").exists()
    assert manager.read_snapshot(A) == AFTER and manager.read_snapshot(B) == UNCHANGED
    assert manager.read_snapshot(A, release_id=1) == BEFORE
    assert manager.read_backup(operation, A) == b"# original\nline\n"
    history = manager.history()
    assert history["versions"][0]["published"] == "2026-12-07"
    assert history["operations"][0]["files"][0]["after"] == raw_hash(AFTER)


def test_repeat_import_and_install(setup):
    manager, package = setup
    first = manager.import_package(package)
    assert not first.duplicate
    second = Manager(manager.vault, manager.state.parent).import_package(package)
    assert second.duplicate and first.fingerprint == second.fingerprint
    manager.apply(second)
    with pytest.raises(VaultError, match="已经安装"):
        manager.import_package(package)
    with pytest.raises(VaultError, match="已经安装"):
        manager.apply(second)


def test_locally_modified_stops_entire_update_and_can_keep(setup):
    manager, package = setup
    (manager.vault / A).write_bytes(b"my edits")
    preview = manager.import_package(package)
    assert statuses(preview)[A] == "conflict"
    with pytest.raises(VaultError, match="未解决"):
        manager.apply(preview)
    assert not (manager.vault / C).exists()
    assert version(manager) == "V1.1"
    manager.apply(preview, {A: Decision("keep")})
    assert (manager.vault / A).read_bytes() == b"my edits"
    assert manager.read_snapshot(A) == AFTER


def test_addition_same_name_and_manual_merge(setup):
    manager, package = setup
    materialize(manager.vault, {C: b"local"})
    preview = manager.import_package(package)
    assert statuses(preview)[C] == "conflict"
    assert manager.comparison(preview.fingerprint, C) == (None, b"local", ADDITION)
    manager.apply(preview, {C: Decision("merge", b"combined")})
    assert (manager.vault / C).read_bytes() == b"combined"
    assert manager.read_snapshot(C) == ADDITION
    manager.rollback()
    assert (manager.vault / C).read_bytes() == b"local"


def test_missing_file_needs_confirmation(setup):
    manager, package = setup
    (manager.vault / A).unlink()
    preview = manager.import_package(package)
    assert statuses(preview)[A] == "missing"
    with pytest.raises(VaultError, match="未解决"):
        manager.apply(preview)
    manager.apply(preview, {A: Decision("incoming")})
    assert (manager.vault / A).read_bytes() == AFTER
    manager.rollback()
    assert not (manager.vault / A).exists()


@pytest.mark.parametrize("field", ["before", "after"])
def test_bad_manifest_hash(setup, tmp_path, field):
    manager, _ = setup
    package = make_package(tmp_path / "tampered.zip", **{field: {A: "a" * 64}})
    if field == "after":
        with pytest.raises(VaultError, match="payload SHA-256"):
            manager.import_package(package)
    else:
        preview = manager.import_package(package)
        assert statuses(preview)[A] == "invalid"
        with pytest.raises(VaultError, match="发布基线"):
            manager.apply(preview)
    assert version(manager) == "V1.1"


@pytest.mark.parametrize("name", ["../escape.md", "D:/escape.md", "D:escape.md", "bar\\escape.md",
                                  "bar/CON.md", "foo. /a.md", "foo/a.md:stream"])
def test_rejects_unsafe_zip_names(setup, tmp_path, name):
    manager, _ = setup
    stored = name.replace("\\", "/")
    package = make_package(tmp_path / "unsafe.zip", extras={stored: b"x"})
    if stored != name:
        package.write_bytes(package.read_bytes().replace(stored.encode(), name.encode()))
    with pytest.raises(VaultError, match="路径|文件名"):
        manager.import_package(package)
    assert not (tmp_path / "escape.md").exists()


def test_base_mismatch_and_gap(setup, tmp_path):
    manager, _ = setup
    jump = make_package(tmp_path / "wrong-base.zip", base="V1.2", version="V1.3")
    with pytest.raises(VaultError, match="基础版本不匹配"):
        manager.import_package(jump)
    package = make_package(tmp_path / "explicit-gap.zip", version="V1.3")
    preview = manager.import_package(package)
    assert preview.package.version_gap
    with pytest.raises(VaultError, match="版本跳跃"):
        manager.apply(preview)
    manager.apply(preview, allow_jump=True)
    assert version(manager) == "V1.3"


def test_automatic_recovery_after_partly_written_update(setup, monkeypatch):
    manager, package = setup
    replace = journal.replace_file

    def fail_after_write(path, temp, data, expected):
        replace(path, temp, data, expected)
        if path.name == Path(C).name and data == ADDITION:
            raise OSError("模拟写入后异常")

    monkeypatch.setattr(journal, "replace_file", fail_after_write)
    with pytest.raises(VaultError, match="已恢复"):
        manager.apply(manager.import_package(package))
    assert version(manager) == "V1.1"
    assert (manager.vault / A).read_bytes() == b"# original\nline\n"
    assert not (manager.vault / C).parent.exists()
    assert not list(manager.vault.rglob(".ovm-*.tmp"))
    assert manager.history()["operations"][0]["status"] == "failed"


def test_rollback_restores_exact_bytes_and_preserves_new_personal_file(setup):
    manager, package = setup
    preview = manager.import_package(package)
    manager.apply(preview)
    personal = (manager.vault / C).parent / "另一个人写的.md"
    personal.write_bytes(b"new note")
    manager.rollback()
    assert version(manager) == "V1.1"
    assert (manager.vault / A).read_bytes() == b"# original\nline\n"
    assert not (manager.vault / C).exists()
    assert personal.read_bytes() == b"new note"
    assert manager.read_snapshot(A) == BEFORE
    assert manager.history()["operations"][0]["kind"] == "rollback"
    assert manager.apply(manager.preview(preview.fingerprint))


def test_rollback_will_not_overwrite_file_edited_after_update(setup):
    manager, package = setup
    manager.apply(manager.import_package(package))
    (manager.vault / A).write_bytes(AFTER.replace(b"\r\n", b"\n"))
    with pytest.raises(VaultError, match="回滚已停止"):
        manager.rollback()
    assert version(manager) == "V1.2"
    assert (manager.vault / C).is_file()
    assert (manager.vault / A).read_bytes() == AFTER.replace(b"\r\n", b"\n")


def test_normalized_latest_and_diff(setup):
    manager, package = setup
    (manager.vault / A).write_bytes(b"# published\nline\n")
    preview = manager.import_package(package)
    assert statuses(preview)[A] == "current"
    base, local, new = manager.comparison(preview.fingerprint, A)
    assert unified_diff(A, base, new).endswith("-# original\n+# published\n line")
    assert unified_diff(A, local, new) == "文本行相同。"
    manager.apply(preview)
    assert (manager.vault / A).read_bytes() == b"# published\nline\n"


def interrupt(manager, package_or_rollback, stage):
    script = """
import os, sys
from vault_manager import Manager, journal
m = Manager(sys.argv[1], sys.argv[2])
original = journal.replace_file
def crash(path, temp, data, expected):
    if sys.argv[4] == 'temp':
        with temp.open('xb') as f:
            f.write(b'partial')
            f.flush()
            os.fsync(f.fileno())
    else:
        original(path, temp, data, expected)
    os._exit(72)
journal.replace_file = crash
if sys.argv[3] == 'rollback':
    m.rollback()
else:
    m.apply(m.import_package(sys.argv[3]))
"""
    proc = subprocess.run([sys.executable, "-c", script, str(manager.vault), str(manager.state.parent),
                           str(package_or_rollback), stage], capture_output=True, timeout=45)
    assert proc.returncode == 72, proc.stderr.decode(errors="replace")


@pytest.mark.parametrize("stage", ["temp", "replace"])
def test_recovery_after_process_exit(setup, stage):
    manager, package = setup
    interrupt(manager, package, stage)
    assert manager.status()["pending"]
    restarted = Manager(manager.vault, manager.state.parent)
    assert restarted.recover()
    assert restarted.recover() is None
    assert not list(manager.vault.rglob(".ovm-*.tmp"))
    assert (manager.vault / A).read_bytes() == b"# original\nline\n"
    assert not (manager.vault / C).exists()
    assert version(manager) == "V1.1"


def test_recovery_after_interrupted_rollback(setup):
    manager, package = setup
    manager.apply(manager.import_package(package))
    interrupt(manager, "rollback", "replace")
    assert manager.recover()
    assert version(manager) == "V1.2"
    assert (manager.vault / A).read_bytes() == AFTER
    assert (manager.vault / C).read_bytes() == ADDITION


def test_recovery_blocks_when_external_edit_would_be_lost(setup):
    manager, package = setup
    interrupt(manager, package, "replace")
    (manager.vault / A).write_bytes(b"unsaved recovery edit")
    with pytest.raises(VaultError, match="恢复暂停"):
        manager.recover()
    assert (manager.vault / A).read_bytes() == b"unsaved recovery edit"
    assert manager.status()["pending"]
    (manager.vault / A).write_bytes(AFTER)
    assert manager.recover()


def test_local_file_changes_after_preview(setup):
    manager, package = setup
    preview = manager.import_package(package)
    (manager.vault / A).write_bytes(b"new edits")
    with pytest.raises(VaultError, match="预览后文件已变化"):
        manager.apply(preview)
    assert not (manager.vault / C).exists()


def test_rejects_unlisted_payload_and_case_collisions(setup, tmp_path):
    manager, _ = setup
    extra = make_package(tmp_path / "extra.zip", wrapper="", extras={"payload/未声明.md": b"extra"})
    with pytest.raises(VaultError, match="未声明"):
        manager.import_package(extra)
    collision = make_package(tmp_path / "case.zip", extras={"Docs/a.md": b"a", "docs/b.md": b"b"})
    with pytest.raises(VaultError, match="大小写冲突"):
        manager.import_package(collision)


def test_manifest_cannot_target_obsidian_settings(setup, tmp_path):
    manager, _ = setup
    name = ".ObsIdIan/config.json"
    manifest = {"base": "V1.1", "version": "V1.2", "files": [
        {"path": name, "before": None, "after": release_hash(b"changed")},
    ]}
    archive = make_zip(tmp_path / "settings.zip", {
        "manifest.json": json.dumps(manifest), f"payload/{name}": b"changed",
    })
    with pytest.raises(VaultError, match="Obsidian 配置"):
        manager.import_package(archive)
    assert (manager.vault / ".obsidian/config.json").read_bytes() == b'{"local": true}'


def test_rejects_zip_links(setup, tmp_path):
    manager, _ = setup
    linked = tmp_path / "link.zip"
    with ZipFile(linked, "w") as archive:
        entry = ZipInfo("link")
        entry.create_system = 3
        entry.external_attr = (stat.S_IFLNK | 0o777) << 16
        archive.writestr(entry, "target")
    with pytest.raises(VaultError, match="链接"):
        manager.import_package(linked)


def test_rejects_windows_junctions_or_posix_symlinks(setup, tmp_path):
    manager, package = setup
    outside = tmp_path / "outside"
    outside.mkdir()
    new_directory = (manager.vault / C).parent
    if os.name == "nt":
        result = subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(new_directory), str(outside)],
                                capture_output=True, timeout=20)
        if b"Access is denied" in result.stderr:
            pytest.skip("当前测试沙箱禁止创建 Windows 目录联接")
        assert result.returncode == 0, result.stderr.decode(errors="replace")
    else:
        new_directory.symlink_to(outside, target_is_directory=True)
    preview = manager.import_package(package)
    assert statuses(preview)[C] == "invalid"
    with pytest.raises(VaultError, match="校验失败"):
        manager.apply(preview)
    assert not list(outside.iterdir())


def test_vault_lock_blocks_a_concurrent_process(setup):
    manager, _ = setup
    with manager._session():
        code = "import sys; from vault_manager import Manager; Manager(*sys.argv[1:]).status()"
        child = subprocess.run([sys.executable, "-c", code, str(manager.vault), str(manager.state.parent)],
                               capture_output=True, text=True, encoding="utf-8", errors="replace",
                               env={**os.environ, "PYTHONIOENCODING": "utf-8"}, timeout=30)
        assert child.returncode != 0 and "另一个管理器进程" in child.stderr


def test_real_release_zip_pair(tmp_path):
    complete, package = (os.environ.get(key) for key in ("OVM_REAL_BASE_ZIP", "OVM_REAL_PATCH_ZIP"))
    if not (complete and package):
        pytest.skip("需提供真实 V1.1 与 V1.2 ZIP")
    prefix = os.environ.get("OVM_REAL_BASE_PREFIX")
    manifest = load_package(Path(package), raw_hash)
    vault = tmp_path / "真实发行包测试 Vault"
    materialize(vault, dict(baseline_files(Path(complete), prefix)))
    personal = vault / "集成测试个人笔记.md"
    assert not personal.exists()
    personal.write_bytes(b"personal")
    manager = Manager(vault, tmp_path / "data")
    manager.initialize(complete, manifest.base, prefix=prefix)
    preview = manager.import_package(package)
    assert all(c.status in {"new", "update", "current"} for c in preview.changes), preview.changes
    manager.apply(preview, allow_jump=True)
    assert version(manager) == manifest.version
    for entry in manifest.entries:
        assert release_hash((vault / entry.path).read_bytes()) == entry.after
        assert release_hash(manager.read_snapshot(entry.path)) == entry.after
    manager.rollback()
    assert version(manager) == manifest.base and personal.read_bytes() == b"personal"
