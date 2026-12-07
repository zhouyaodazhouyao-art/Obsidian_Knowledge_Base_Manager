import json
import os
import subprocess
import sys

import pytest

from test_engine import A, AFTER, BASE, C, make_package, make_zip, materialize
from vault_manager import Manager


def test_cli_roundtrip(tmp_path):
    vault = tmp_path / "CLI 中文 Vault"
    materialize(vault, BASE)
    full = make_zip(tmp_path / "full.zip", BASE)
    package = make_package(tmp_path / "patch.zip", wrapper="")
    env = {**os.environ, "LOCALAPPDATA": str(tmp_path / "settings"), "PYTHONIOENCODING": "utf-8"}
    cli = [sys.executable, "-m", "vault_manager", "--vault", str(vault), "--json"]

    def run(*args):
        proc = subprocess.run([*cli, *args], env=env, capture_output=True, encoding="utf-8", timeout=30)
        assert proc.returncode == 0, proc.stderr
        return json.loads(proc.stdout)

    assert run("init", str(full), "V1.1", "--prefix", "")["changes"]
    fingerprint = run("import", str(package))["fingerprint"]
    assert run("diff", fingerprint, A).startswith("--- 本地/")
    assert run("update", fingerprint)["status"] == "更新完成"
    assert run("status")["release"]["version"] == "V1.2"
    assert run("rollback", "--yes")["status"] == "回滚完成"
    assert run("history")["versions"][1]["current"]
    assert (vault / A).read_bytes() == BASE[A]
    assert not (vault / C).exists()
    supplemental = make_zip(tmp_path / "supplement.zip", {"knowledge.md": "密钥需要定期轮换。"})
    points = run("import", str(supplemental))
    assert points["mode"] == "supplement" and points["points"][0]["status"] == "new"
    fingerprint = points["fingerprint"]
    assert run("supplement-preview", fingerprint)["token"] == points["token"]
    assert run("supplement-apply", fingerprint, points["token"])["status"] == "知识补充完成"
    assert run("status")["release"]["version"] == "V1.1"
    assert run("rollback", "--yes")["status"] == "回滚完成"
    assert not (vault / "knowledge.md").exists()


def test_desktop_conflict_and_rollback(tmp_path, monkeypatch):
    pytest.importorskip("PySide6")
    monkeypatch.setenv("QT_QPA_PLATFORM", os.environ.get("OVM_TEST_PLATFORM", "offscreen"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "appdata"))
    from PySide6.QtCore import QEventLoop, QSettings, QTimer, Qt
    from PySide6.QtGui import QFont
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication
    from vault_manager import gui

    vault = tmp_path / "桌面测试 Vault"
    materialize(vault, BASE)
    full = make_zip(tmp_path / "full.zip", BASE)
    package = make_package(tmp_path / "patch.zip")
    manager = Manager(vault)
    manager.initialize(full, "V1.1", prefix="")
    (vault / A).write_bytes(b"edited locally")

    settings_file = tmp_path / "settings.ini"
    monkeypatch.setattr(gui, "QSettings", lambda *_: QSettings(str(settings_file), QSettings.Format.IniFormat))
    app = QApplication.instance() or QApplication([])
    app.setFont(QFont("Microsoft YaHei UI", 10))
    window = gui.MainWindow(vault)
    window.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    notices = []
    monkeypatch.setattr(window, "message", lambda *args, **kw: notices.append(args) or True)

    def wait(target=window):
        if target.task is None:
            return
        loop = QEventLoop()
        timeout = QTimer()
        timeout.setSingleShot(True)
        timeout.timeout.connect(loop.quit)
        target.task.finished.connect(loop.quit)
        timeout.start(15_000)
        loop.exec()
        assert target.task is None, "GUI task timed out"

    def click(widget):
        QTest.mouseClick(widget, Qt.MouseButton.LeftButton)
        wait()

    try:
        window.show()
        wait()
        assert "V1.1" in window.location.text()
        window.import_zip(str(package))
        wait()
        assert window.table.rowCount() == 2
        assert not window.apply.isEnabled()
        window.table.selectRow(0)
        click(window.diff_button)
        assert "-edited locally" in window.diff.toPlainText()
        assert "待处理 1" in window.summary.text()
        click(window.incoming)
        assert window.apply.isEnabled()
        if screenshot := os.environ.get("OVM_TEST_SCREENSHOT"):
            assert window.grab().save(screenshot)
        click(window.apply)
        assert "V1.2" in window.location.text()
        assert (vault / A).read_bytes() == AFTER
        click(window.rollback)
        assert "V1.1" in window.location.text()
        assert (vault / A).read_bytes() == b"edited locally"
        assert [title for title, _ in notices] == ["确认使用新版", "确认更新", "更新完成", "确认回滚", "回滚完成"]
        window.settings.sync()
        reopened = gui.MainWindow()
        try:
            wait(reopened)
            assert reopened.manager.vault == vault
        finally:
            reopened.close()
    finally:
        window.close()
        app.processEvents()


def test_desktop_accepts_knowledge_zip_without_baseline(tmp_path, monkeypatch):
    pytest.importorskip("PySide6")
    monkeypatch.setenv("QT_QPA_PLATFORM", os.environ.get("OVM_TEST_PLATFORM", "offscreen"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "appdata"))
    from PySide6.QtCore import QEventLoop, QSettings, QTimer, Qt
    from PySide6.QtGui import QFont
    from PySide6.QtWidgets import QApplication, QDialogButtonBox, QPushButton, QTableWidget
    from vault_manager import gui

    vault = tmp_path / "未建基线的知识库"
    note = "服务.md"
    original = "请求超时后重试 3 次。\n".encode()
    materialize(vault, {note: original})
    bundle = make_zip(tmp_path / "知识补充.zip", {
        note: "请求超时后重试 3 次。\n请求超时后重试 5 次。\n请求必须携带租户标识。\n",
    })
    monkeypatch.setattr(gui, "QSettings", lambda *_: QSettings(str(tmp_path / "prefs.ini"), QSettings.Format.IniFormat))
    app = QApplication.instance() or QApplication([])
    app.setFont(QFont("Microsoft YaHei UI", 10))
    window = gui.MainWindow(vault)
    window.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    messages = []
    monkeypatch.setattr(window, "message", lambda title, text, **kwargs: messages.append((title, text)) or True)
    loop = QEventLoop()
    timeout = QTimer()
    timeout.setSingleShot(True)
    poll = QTimer()
    errors = []
    stage = "open"

    def advance():
        nonlocal stage
        dialog = app.activeModalWidget()
        try:
            if stage == "open" and window.task is None:
                assert window.drop.browse.isEnabled()
                assert "尚未建立发布基线" in window.location.text()
                stage = "review"
                window.import_zip(str(bundle))
            elif stage == "review" and dialog and dialog.windowTitle() == "知识补充预览":
                grid = dialog.findChild(QTableWidget)
                assert {grid.item(i, 0).text() for i in range(grid.rowCount())} == {
                    "重复跳过", "疑似重复或冲突", "新增",
                }
                confirm = dialog.findChild(QDialogButtonBox).button(QDialogButtonBox.StandardButton.Ok)
                assert not confirm.isEnabled()
                row = next(i for i in range(grid.rowCount()) if grid.item(i, 0).text() == "疑似重复或冲突")
                grid.selectRow(row)
                skip = next(button for button in dialog.findChildren(QPushButton) if button.text() == "跳过")
                skip.click()
                assert confirm.isEnabled()
                if screenshot := os.environ.get("OVM_TEST_SUPPLEMENT_SCREENSHOT"):
                    assert dialog.grab().save(screenshot)
                stage = "apply"
                confirm.click()
            elif stage == "apply" and messages:
                assert messages[-1][0] == "知识补充完成", messages
                assert (vault / note).read_bytes() == original + "\n请求必须携带租户标识。\n".encode()
                assert window.rollback.isEnabled()
                stage = "rollback"
                window.rollback.click()
            elif stage == "rollback" and window.task is None:
                assert messages[-1][0] == "回滚完成", messages
                assert (vault / note).read_bytes() == original
                stage = "done"
                loop.quit()
        except Exception as exc:
            errors.append(exc)
            if dialog:
                dialog.reject()
            loop.quit()

    def stop():
        if dialog := app.activeModalWidget():
            dialog.reject()
        loop.quit()

    try:
        window.show()
        poll.timeout.connect(advance)
        timeout.timeout.connect(stop)
        poll.start(40)
        timeout.start(20_000)
        loop.exec()
        if errors:
            raise errors[0]
        assert stage == "done", (stage, messages)
    finally:
        poll.stop()
        timeout.stop()
        window.close()
        app.processEvents()
