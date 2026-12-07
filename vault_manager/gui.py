"""Chinese PySide6 desktop interface for the Vault manager."""

from __future__ import annotations

from collections import Counter
from pathlib import Path

from PySide6.QtCore import QSettings, Qt, QThread, Signal
from PySide6.QtGui import QCloseEvent, QFont
from PySide6.QtWidgets import (
    QApplication, QDialog, QDialogButtonBox, QFileDialog, QFormLayout, QFrame, QHBoxLayout,
    QHeaderView, QLabel, QLineEdit, QMainWindow, QMessageBox, QPlainTextEdit, QPushButton,
    QSplitter, QTabWidget, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget,
)

from . import supplement
from .engine import CONFLICTS, LABELS, Decision, Manager, unified_diff
from .filesystem import digest
from .package import VaultError

DECISIONS = {"keep": "保留本地", "incoming": "使用新版", "merge": "手动合并"}
RESULTS = {"active": "待恢复", "success": "成功", "failed": "失败，已恢复", "recovered": "中断，已恢复"}
EVENTS = {
    "baseline_initialized": "建立发布基线", "package_imported": "导入增量包",
    "package_reopened": "重新打开增量包", "package_rejected": "拒绝增量包", "update_started": "开始更新",
    "rollback_started": "开始回滚", "rollback_blocked": "回滚已停止", "operation_committed": "版本已提交",
    "operation_restored": "已恢复文件", "recovery_blocked": "恢复暂停",
    "supplement_imported": "导入知识补充包", "supplement_started": "开始补充知识",
}
TEXT_DISPLAY_LIMIT = 2 * 1024 * 1024

STYLE = """
QMainWindow, QDialog { background: #f2f5f7; color: #17333d; }
QLabel#title { font-size: 21pt; font-weight: 700; color: #17333d; }
QLabel#summary { font-size: 11pt; font-weight: 600; color: #185563; padding: 6px 0; }
QFrame#drop { background: #e8f3f4; border: 1px dashed #6e9da5; border-radius: 8px; }
QPushButton { background: white; border: 1px solid #bdcbd2; border-radius: 5px; padding: 6px 12px; }
QPushButton:hover { background: #e5f1f3; }
QPushButton#primary { background: #126575; color: white; border-color: #126575; font-weight: 700; }
QPushButton#primary:hover { background: #164f5c; }
QPushButton:disabled, QPushButton#primary:disabled { background: #e6ebee; color: #63747c; border-color: #d7dfe3; }
QPlainTextEdit, QTableWidget, QLineEdit { background: white; border: 1px solid #cbd7dc; }
QHeaderView::section { background: #e8eef1; padding: 6px; border: 0; }
QTableWidget::item:selected { background: #226777; color: white; }
"""


def button(text, callback):
    widget = QPushButton(text)
    widget.clicked.connect(callback)
    return widget


def text_panel(text="", *, editable=False):
    widget = QPlainTextEdit(text)
    widget.setReadOnly(not editable)
    widget.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
    widget.setFont(QFont("Consolas", 10))
    return widget


def time_text(value):
    if not value:
        return "—"
    from datetime import datetime

    try:
        return datetime.fromisoformat(value).astimezone().strftime("%Y-%m-%d %H:%M:%S") if "T" in value else value
    except ValueError:
        return value


class ZipDrop(QFrame):
    selected = Signal(str)

    def __init__(self):
        super().__init__()
        self.setObjectName("drop")
        self.setAcceptDrops(True)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(14, 12, 14, 12)
        self.hint = QLabel("请先选择知识库")
        layout.addWidget(self.hint, 1)
        self.browse = button("选择 ZIP…", self.choose)
        layout.addWidget(self.browse)

    def choose(self):
        path, _ = QFileDialog.getOpenFileName(self, "选择更新包或知识补充包", "", "ZIP 压缩包 (*.zip)")
        if path:
            self.selected.emit(path)

    def dragEnterEvent(self, event):
        urls = event.mimeData().urls()
        if len(urls) == 1 and urls[0].isLocalFile() and Path(urls[0].toLocalFile()).suffix.lower() == ".zip":
            event.acceptProposedAction()

    def dropEvent(self, event):
        urls = event.mimeData().urls()
        if len(urls) == 1 and urls[0].isLocalFile() and Path(urls[0].toLocalFile()).suffix.lower() == ".zip":
            self.selected.emit(urls[0].toLocalFile())
            event.acceptProposedAction()


class Task(QThread):
    def __init__(self, work, done, parent):
        super().__init__(parent)
        self.work = work
        self.done = done
        self.result = None
        self.error = None

    def run(self):
        try:
            self.result = self.work()
        except Exception as exc:
            self.error = str(exc) or type(exc).__name__


def dialog(parent, title, width=850, height=560):
    window = QDialog(parent)
    window.setWindowTitle(title)
    window.resize(width, height)
    return window, QVBoxLayout(window)


def dialog_buttons(layout, window, choices):
    box = QDialogButtonBox(choices)
    box.accepted.connect(window.accept)
    box.rejected.connect(window.reject)
    for standard, label in (
        (QDialogButtonBox.StandardButton.Ok, "确定"),
        (QDialogButtonBox.StandardButton.Cancel, "取消"),
        (QDialogButtonBox.StandardButton.Close, "关闭"),
    ):
        if box.button(standard):
            box.button(standard).setText(label)
    layout.addWidget(box)
    return box


class MainWindow(QMainWindow):
    def __init__(self, vault=None):
        super().__init__()
        self.settings = QSettings("ObsidianVaultManager", "Desktop")
        self.manager = None
        self.status_data = None
        self.preview = None
        self.changes = ()
        self.decisions = {}
        self.task = None
        self.setWindowTitle("Obsidian 知识库更新管理器")
        self.resize(1080, 760)
        self.setMinimumSize(780, 560)
        self.setStyleSheet(STYLE)
        self.build()
        self.refresh_buttons()
        previous = vault or self.settings.value("vault", "")
        if previous:
            self.open_vault(previous)

    def build(self):
        widget = QWidget()
        self.setCentralWidget(widget)
        layout = QVBoxLayout(widget)
        layout.setContentsMargins(22, 16, 22, 12)
        layout.setSpacing(10)
        top = QHBoxLayout()
        title = QLabel("知识库更新")
        title.setObjectName("title")
        self.choose_vault = button("选择知识库…", self.select_vault)
        top.addWidget(title, 1)
        top.addWidget(self.choose_vault)
        layout.addLayout(top)
        self.location = QLabel("请选择已有的 Obsidian 知识库目录")
        self.location.setTextFormat(Qt.TextFormat.PlainText)
        self.location.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.location.setWordWrap(True)
        layout.addWidget(self.location)
        actions = QHBoxLayout()
        self.baseline = button("导入完整发布 ZIP…", self.initialize)
        self.compare = button("比较发布基线", self.compare_release)
        self.history = button("历史版本", self.show_history)
        self.logs = button("更新日志", self.show_logs)
        self.recover = button("恢复中断操作", self.recover_interrupted)
        self.rollback = button("回滚", self.rollback_update)
        for action in (self.baseline, self.compare, self.history, self.logs, self.recover, self.rollback):
            actions.addWidget(action)
        actions.addStretch()
        layout.addLayout(actions)
        self.drop = ZipDrop()
        self.drop.selected.connect(self.import_zip)
        layout.addWidget(self.drop)
        self.summary = QLabel()
        self.summary.setTextFormat(Qt.TextFormat.PlainText)
        self.summary.setWordWrap(True)
        self.summary.setObjectName("summary")
        layout.addWidget(self.summary)
        split = QSplitter(Qt.Orientation.Vertical)
        self.table = QTableWidget(0, 3)
        self.table.setHorizontalHeaderLabels(["文件路径", "状态", "冲突处理"])
        header = self.table.horizontalHeader()
        header.setMinimumSectionSize(105)
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for column in (1, 2):
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.ResizeToContents)
        self.table.verticalHeader().setVisible(False)
        self.table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.setAlternatingRowColors(True)
        self.table.itemSelectionChanged.connect(self.selection_changed)
        self.table.cellDoubleClicked.connect(lambda *_: self.show_diff())
        split.addWidget(self.table)
        self.diff = text_panel()
        self.diff.setPlaceholderText("选中文件后可查看逐行差异")
        split.addWidget(self.diff)
        split.setSizes([300, 210])
        layout.addWidget(split, 1)
        bottom = QHBoxLayout()
        self.diff_button = button("查看 Diff", self.show_diff)
        self.keep = button("保留本地", lambda: self.resolve("keep"))
        self.incoming = button("使用新版…", lambda: self.resolve("incoming"))
        self.merge = button("手动三方合并…", self.merge_conflict)
        self.refresh = button("刷新预览", self.refresh_preview)
        self.apply = button("备份并更新", self.apply_preview)
        self.apply.setObjectName("primary")
        for action in (self.diff_button, self.keep, self.incoming, self.merge, self.refresh):
            bottom.addWidget(action)
        bottom.addStretch()
        bottom.addWidget(self.apply)
        layout.addLayout(bottom)
        self.statusBar().showMessage("就绪")

    def selected_change(self):
        row = self.table.currentRow()
        return self.changes[row] if 0 <= row < len(self.changes) else None

    def refresh_buttons(self):
        free = self.task is None
        status = self.status_data or {}
        release, pending = status.get("release"), status.get("pending")
        ready = free and bool(release) and not pending
        change = self.selected_change()
        self.choose_vault.setEnabled(free)
        self.baseline.setEnabled(free and bool(self.manager) and not release and not pending)
        self.compare.setEnabled(ready)
        self.history.setEnabled(free and bool(self.manager))
        self.logs.setEnabled(free and bool(self.manager))
        self.recover.setEnabled(free and bool(pending))
        self.rollback.setEnabled(free and bool(status.get("can_rollback")) and not pending)
        self.drop.setEnabled(free and bool(self.manager) and not pending)
        self.drop.hint.setText("请恢复中断操作后导入 ZIP" if pending else
                               "拖入发布增量 ZIP 或 Markdown 知识补充 ZIP" if self.manager else "请先选择知识库")
        self.diff_button.setEnabled(ready and bool(change))
        self.refresh.setEnabled(ready and bool(self.preview))
        conflict = ready and self.preview is not None and change is not None and change.status in CONFLICTS
        for widget in (self.keep, self.incoming, self.merge):
            widget.setEnabled(conflict)
        unresolved = sum(c.status in CONFLICTS and c.path not in self.decisions for c in self.changes)
        invalid = sum(c.status == "invalid" for c in self.changes)
        self.apply.setEnabled(ready and bool(self.preview) and not unresolved and not invalid)
        counts = Counter(change.status for change in self.changes)
        if self.preview:
            package = self.preview.package
            module = f" · {package.module}" if package.module else ""
            self.summary.setText(
                f"{package.base} → {package.version}{module}    "
                f"新增 {counts['new']}    更新 {counts['update']}    跳过 {counts['current']}    "
                f"冲突 {counts['conflict'] + counts['missing']}（待处理 {unresolved}）    校验失败 {invalid}"
                + ("    需确认版本跳跃" if package.version_gap else "")
            )
        elif self.changes:
            self.summary.setText(
                f"发布快照对比    一致 {counts['current']}    本地修改 {counts['conflict']}    "
                f"缺失 {counts['missing']}    仅本地 {counts['local_only']}    校验失败 {invalid}"
            )
        else:
            self.summary.clear()

    def run_task(self, message, work, done):
        if self.task is not None:
            return
        self.task = Task(work, done, self)
        self.task.finished.connect(self.task_finished)
        self.statusBar().showMessage(message)
        self.refresh_buttons()
        self.task.start()

    def task_finished(self):
        task, self.task = self.task, None
        self.refresh_buttons()
        self.statusBar().showMessage("就绪")
        if task.error:
            self.message("操作未完成", task.error)
            if self.manager and task.work != self.manager.status:
                self.run_task("正在检查操作状态…", self.manager.status, self.show_status)
        else:
            task.done(task.result)
        task.deleteLater()

    def message(self, title, text, *, confirm=False):
        window = QMessageBox(self)
        window.setWindowTitle(title)
        window.setTextFormat(Qt.TextFormat.PlainText)
        window.setText(text)
        window.setIcon(QMessageBox.Icon.Question if confirm else QMessageBox.Icon.Information)
        if confirm:
            window.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
            window.button(QMessageBox.StandardButton.Yes).setText("确认")
            window.button(QMessageBox.StandardButton.No).setText("取消")
            window.setDefaultButton(QMessageBox.StandardButton.No)
        else:
            window.setStandardButtons(QMessageBox.StandardButton.Ok)
            window.button(QMessageBox.StandardButton.Ok).setText("确定")
        return window.exec() == QMessageBox.StandardButton.Yes

    def select_vault(self):
        path = QFileDialog.getExistingDirectory(self, "选择已有的 Obsidian 知识库",
                                                str(self.manager.vault) if self.manager else "")
        if path:
            self.open_vault(path)

    def open_vault(self, path):
        def work():
            manager = Manager(path)
            try:
                recovered = manager.recover()
                result = "已恢复上次中断的操作。" if recovered else ""
            except (VaultError, OSError) as exc:
                result = str(exc)
            return manager, manager.status(), result

        def done(result):
            self.manager, status, recovery = result
            self.settings.setValue("vault", str(self.manager.vault))
            self.show_status(status)
            self.show_changes(())
            if recovery:
                self.message("中断操作", recovery)

        self.run_task("正在打开知识库…", work, done)

    def show_status(self, status):
        self.status_data = status
        release = status["release"]
        version = release["version"] if release else "尚未建立发布基线"
        pending = "    有中断操作待恢复" if status["pending"] else ""
        self.location.setText(f"知识库  {status['vault']}\n当前版本  {version}{pending}")
        self.refresh_buttons()

    def initialize(self):
        source, _ = QFileDialog.getOpenFileName(self, "选择完整发布 ZIP", "", "ZIP 压缩包 (*.zip)")
        if not source:
            return
        window, layout = dialog(self, "建立发布基线", 520, 175)
        form = QFormLayout()
        version, prefix, published = QLineEdit(), QLineEdit(), QLineEdit()
        version.setPlaceholderText("例如 V1.1")
        prefix.setPlaceholderText("自动识别一层包装目录，填写 / 指定根目录")
        published.setPlaceholderText("可留空，例如 2026-12-07")
        for label, field in (("发布版本", version), ("ZIP 内目录", prefix), ("发布时间", published)):
            form.addRow(label, field)
        layout.addLayout(form)
        dialog_buttons(layout, window, QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        if not window.exec():
            return
        value = prefix.text().strip()

        # Copy widget values on the UI thread before reading the archive.
        release_label, date = version.text().strip(), published.text().strip() or None

        def work():
            changes = self.manager.initialize(source, release_label,
                                              prefix="" if value == "/" else (value or None), published_at=date)
            return self.manager.status(), changes

        def done(result):
            status, changes = result
            self.show_status(status)
            self.show_changes(changes)
            self.statusBar().showMessage("发布基线已建立，未写入知识库文件。")

        self.run_task("正在建立发布基线…", work, done)

    def compare_release(self):
        self.run_task("正在比较发布基线…", self.manager.compare_baseline, self.show_changes)

    def import_zip(self, path):
        self.run_task("正在校验 ZIP 并生成预览…", lambda: self.manager.import_zip(path), self.show_import)

    def show_import(self, result):
        if not isinstance(result, supplement.SupplementPreview):
            self.show_preview(result)
            return
        decisions = self.review_supplement(result)
        if decisions is not None:
            self.run_task(
                "正在复验知识点并备份…",
                lambda: self.finish_operation(lambda: self.manager.apply_supplement(result, decisions)),
                lambda outcome: self.operation_done("知识补充完成", outcome),
            )

    def review_supplement(self, preview):
        window, layout = dialog(self, "知识补充预览", 990, 680)
        counts = Counter(row.status for row in preview.points)
        message = QLabel(f"{preview.source}    新增 {counts['new']}    重复 {counts['duplicate']}    "
                         f"待确认 {counts['review']}")
        message.setTextFormat(Qt.TextFormat.PlainText)
        message.setWordWrap(True)
        layout.addWidget(message)
        if preview.unreadable:
            notice = QLabel(f"{len(preview.unreadable)} 篇本地笔记无法参与匹配，见悬停提示。")
            notice.setToolTip("\n".join(preview.unreadable))
            layout.addWidget(notice)
        grid = QTableWidget(len(preview.points), 4)
        grid.setHorizontalHeaderLabels(["状态", "目标笔记", "知识点", "处理"])
        grid.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        grid.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        grid.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        grid.verticalHeader().setVisible(False)
        grid.horizontalHeader().setMinimumSectionSize(132)
        grid.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        for i, row in enumerate(preview.points):
            values = (supplement.LABELS[row.status], row.point.path, row.point.text.splitlines()[0],
                      {"new": "添加", "duplicate": "跳过", "review": "待确认"}[row.status])
            for j, value in enumerate(values):
                item = QTableWidgetItem(value)
                item.setToolTip(value)
                grid.setItem(i, j, item)
        layout.addWidget(grid, 3)

        comparison = QSplitter(Qt.Orientation.Horizontal)
        incoming, local = text_panel(), text_panel()
        for title, panel in (("待导入知识点", incoming), ("匹配的现有内容", local)):
            group = QWidget()
            group_layout = QVBoxLayout(group)
            group_layout.setContentsMargins(0, 0, 0, 0)
            group_layout.addWidget(QLabel(title))
            group_layout.addWidget(panel)
            comparison.addWidget(group)
        comparison.setSizes([480, 480])
        layout.addWidget(comparison, 2)

        actions = QHBoxLayout()
        actions.addStretch()
        layout.addLayout(actions)
        buttons = dialog_buttons(layout, window, QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        confirm = buttons.button(QDialogButtonBox.StandardButton.Ok)
        confirm.setText("备份并添加")
        decisions = {}

        def set_choice(action):
            row_id = grid.currentRow()
            row = preview.points[row_id]
            text = ""
            if action == "edit":
                editor, editor_layout = dialog(window, "只保留需要新增的内容", 650, 360)
                prior = decisions.get(row.id)
                field = text_panel(prior.text if prior and prior.action == "edit" else row.point.text, editable=True)
                field.setLineWrapMode(QPlainTextEdit.LineWrapMode.WidgetWidth)
                editor_layout.addWidget(field)
                editor_buttons = dialog_buttons(editor_layout, editor, QDialogButtonBox.StandardButton.Ok |
                                                 QDialogButtonBox.StandardButton.Cancel)
                save = editor_buttons.button(QDialogButtonBox.StandardButton.Ok)
                field.textChanged.connect(lambda: save.setEnabled(bool(field.toPlainText().strip())))
                if not editor.exec():
                    return
                text = field.toPlainText().strip()
            decisions[row.id] = supplement.Review(action, text)
            grid.item(row_id, 3).setText({"include": "添加", "edit": "编辑后添加", "skip": "跳过"}[action])
            refresh()

        for label, action in (("添加原文", "include"), ("编辑后添加…", "edit"), ("跳过", "skip")):
            actions.addWidget(button(label, lambda checked=False, action=action: set_choice(action)))

        def refresh():
            row_id = grid.currentRow()
            current = preview.points[row_id] if row_id >= 0 else None
            for i in range(1, actions.count()):
                actions.itemAt(i).widget().setEnabled(current is not None and current.status != "duplicate")
            if current:
                incoming.setPlainText("\n".join((*current.point.headings, current.point.text)))
                match = current.match
                local.setPlainText("\n".join((match.path, *match.headings, "", match.text))
                                   if match else "未找到相似内容。")
            pending = sum(row.status == "review" and row.id not in decisions for row in preview.points)
            adds = sum(
                (choice.action != "skip" if (choice := decisions.get(row.id)) else row.status == "new")
                for row in preview.points
            )
            confirm.setEnabled(not pending and bool(adds))
            confirm.setToolTip(f"还有 {pending} 条疑似重复或冲突待确认" if pending else "")
            message.setText(f"{preview.source}    新增 {counts['new']}    重复 {counts['duplicate']}    "
                            f"待确认 {pending}    将添加 {adds}")

        grid.itemSelectionChanged.connect(refresh)
        grid.selectRow(0)
        refresh()
        return decisions if window.exec() else None

    def show_preview(self, preview):
        self.show_changes(preview.changes, preview)
        if preview.duplicate:
            self.statusBar().showMessage("此包已导入，已刷新预览。")

    def show_changes(self, changes, preview=None):
        self.preview, self.changes, self.decisions = preview, changes, {}
        self.table.blockSignals(True)
        self.table.clearContents()
        self.table.setRowCount(len(changes))
        for row, change in enumerate(changes):
            for column, value in enumerate((change.path, LABELS[change.status], "")):
                item = QTableWidgetItem(value)
                item.setToolTip(change.detail if column == 1 and change.detail else value)
                self.table.setItem(row, column, item)
        self.table.clearSelection()
        self.table.setCurrentItem(None)
        self.table.blockSignals(False)
        self.diff.clear()
        self.refresh_buttons()

    def selection_changed(self):
        self.diff.clear()
        self.refresh_buttons()

    def refresh_preview(self):
        self.run_task("正在刷新预览…", lambda: self.manager.preview(self.preview.fingerprint), self.show_preview)

    def show_diff(self):
        change = self.selected_change()
        if not change:
            return
        if change.status == "invalid":
            self.diff.setPlainText(change.detail)
            return

        def work():
            if self.preview:
                _, left, right = self.manager.comparison(self.preview.fingerprint, change.path)
            else:
                left, right = self.manager.baseline_comparison(change.path)
            if any(len(data or b"") > TEXT_DISPLAY_LIMIT for data in (left, right)):
                return "文件超出桌面差异显示限制。可使用 CLI 查看。"
            return unified_diff(change.path, left, right)

        def done(result):
            if self.selected_change() == change:
                self.diff.setPlainText(result)

        self.run_task("正在生成逐行差异…", work, done)

    def resolve(self, action):
        change = self.selected_change()
        if not change or change.status not in CONFLICTS:
            return
        if action == "incoming" and not self.message("确认使用新版", f"用发布版本替换此路径的本地状态？\n{change.path}",
                                                      confirm=True):
            return
        self.record_decision(change.path, Decision(action))

    def record_decision(self, path, decision):
        self.decisions[path] = decision
        row = next(i for i, change in enumerate(self.changes) if change.path == path)
        self.table.item(row, 2).setText(DECISIONS[decision.action])
        self.refresh_buttons()

    def merge_conflict(self):
        change = self.selected_change()
        if not change or change.status not in CONFLICTS:
            return

        def work():
            base, local, incoming = self.manager.comparison(self.preview.fingerprint, change.path)
            if digest(local) != change.local_hash:
                raise VaultError("该文件在预览后变化，请刷新预览。")
            if any(len(data or b"") > TEXT_DISPLAY_LIMIT for data in (base, local, incoming)):
                raise VaultError("文件超出桌面编辑限制，可使用 CLI 的 --merge 导入合并结果。")
            try:
                return tuple(None if data is None else data.decode("utf-8-sig") for data in (base, local, incoming))
            except UnicodeError as exc:
                raise VaultError("该文件无法按 UTF-8 编辑，可使用 CLI 导入合并结果。") from exc

        self.run_task("正在读取三方合并内容…", work, lambda result: self.edit_merge(change.path, result))

    def edit_merge(self, path, inputs):
        window, layout = dialog(self, "手动三方合并")
        label = QLabel(path)
        label.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(label)
        split = QSplitter(Qt.Orientation.Horizontal)
        tabs = QTabWidget()
        for title, content in zip(("Base · 发布基线", "Local · 本地", "Incoming · 新版"), inputs, strict=True):
            tabs.addTab(text_panel(content if content is not None else "（文件不存在）"), title)
        split.addWidget(tabs)
        prior = self.decisions.get(path)
        initial = prior.merged.decode("utf-8") if prior and prior.action == "merge" else inputs[1]
        editor = text_panel(initial or "", editable=True)
        editor.setPlaceholderText("编辑合并结果")
        split.addWidget(editor)
        split.setSizes([400, 450])
        layout.addWidget(split, 1)
        buttons = dialog_buttons(layout, window, QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.button(QDialogButtonBox.StandardButton.Ok).setText("保存合并结果")
        if window.exec():
            self.record_decision(path, Decision("merge", editor.toPlainText().encode("utf-8")))

    def apply_preview(self):
        preview, decisions = self.preview, self.decisions.copy()
        gap = "\n此包声明跨版本更新。" if preview.package.version_gap else ""
        if not self.message("确认更新", f"备份并更新至 {preview.package.version}？{gap}", confirm=True):
            return
        self.run_task("正在备份并更新…",
                      lambda: self.finish_operation(lambda: self.manager.apply(preview, decisions, allow_jump=True)),
                      lambda result: self.operation_done("更新完成", result))

    def finish_operation(self, action):
        operation = action()
        return operation, self.manager.status()

    def operation_done(self, title, result):
        operation, status = result
        self.show_status(status)
        self.show_changes(())
        self.message(title, f"操作编号  {operation}\n备份数据库  {status['database']}")

    def rollback_update(self):
        if self.message("确认回滚", "回滚最近一次更新或知识补充，并恢复操作前的文件内容？", confirm=True):
            self.run_task("正在校验并回滚…", lambda: self.finish_operation(self.manager.rollback),
                          lambda result: self.operation_done("回滚完成", result))

    def recover_interrupted(self):
        self.run_task("正在恢复中断操作…", lambda: self.finish_operation(self.manager.recover),
                      lambda result: self.operation_done("恢复完成", result))

    def show_history(self):
        self.run_task("正在读取版本历史…", self.manager.history, self.history_dialog)

    def history_dialog(self, data):
        window, layout = dialog(self, "历史版本")
        tabs = QTabWidget()
        versions = [
            f"{row['version']}{'（当前）' if row['current'] else ''}\n"
            f"发布  {time_text(row['published'])}    安装  {time_text(row['installed'])}\n"
            f"发布快照 #{row['id']} · {row['file_count']} 个文件"
            for row in data["versions"]
        ]
        tabs.addTab(text_panel("\n\n".join(versions) or "尚无版本记录。"), "已安装版本")
        operations = []
        for row in data["operations"]:
            kind = {"update": "发布更新", "rollback": "回滚", "supplement": "知识补充"}[row["kind"]]
            label = kind if row["kind"] == "supplement" else f"{kind} → {row['target_version']}"
            lines = [
                f"{label}    {RESULTS[row['status']]}    {time_text(row['started'])}",
                f"操作编号  {row['id']}", f"备份数据库  {row['backup']}",
            ]
            if row["error"]:
                lines.append(row["error"])
            lines.extend(f"  {item['path']}    {DECISIONS.get(item['decision'], LABELS.get(item['decision'], kind))}"
                         for item in row["files"])
            operations.append("\n".join(lines))
        tabs.addTab(text_panel("\n\n".join(operations) or "尚无更新或回滚记录。"), "更新与备份")
        layout.addWidget(tabs)
        dialog_buttons(layout, window, QDialogButtonBox.StandardButton.Close)
        window.exec()

    def show_logs(self):
        self.run_task("正在读取审计日志…", self.manager.logs, self.logs_dialog)

    def logs_dialog(self, records):
        window, layout = dialog(self, "更新日志")
        text = "\n\n".join(f"{time_text(row['timestamp'])}  {EVENTS.get(row['event'], row['event'])}\n{row['detail']}"
                           for row in records)
        layout.addWidget(text_panel(text or "尚无日志。"))
        dialog_buttons(layout, window, QDialogButtonBox.StandardButton.Close)
        window.exec()

    def closeEvent(self, event: QCloseEvent):
        if self.task is not None:
            event.ignore()
            self.statusBar().showMessage("操作进行中，请等待结束后关闭。")
        else:
            super().closeEvent(event)


def launch(vault=None):
    app = QApplication([])
    app.setApplicationName("Obsidian 知识库更新管理器")
    app.setFont(QFont("Microsoft YaHei UI", 10))
    window = MainWindow(vault)
    window.show()
    return app.exec()
