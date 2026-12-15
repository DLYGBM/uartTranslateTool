"""主窗口右侧常驻的“快速发送”面板。

支持在 ZMODEM 与 DPUART 之间切换，两种协议各自保存一份文件列表和勾选状态；
面板与对应协议的“上传列表…”对话框共用数据，选好文件点一下就发送。

DPUART 模式下每个文件一行，行尾提供“发送”和“暂停/继续”按钮。DPUART 的
多会话发送器允许暂停一个文件后继续发送其他文件；ZMODEM 没有多会话能力，
因此不显示逐文件按钮。
"""

from __future__ import annotations

import os
from typing import Iterable, Optional

from PyQt6.QtCore import QSignalBlocker, Qt, pyqtSignal
from PyQt6.QtGui import QBrush, QColor
from PyQt6.QtWidgets import (
    QComboBox,
    QDockWidget,
    QFileDialog,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMessageBox,
    QPushButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ..core.common import file_key, human_size

# QTreeWidgetItem 的自定义数据角色：保存不带状态后缀的原始文件名/大小文本
_BASE_TEXT_ROLE = int(Qt.ItemDataRole.UserRole) + 1

# 逐文件按钮上方的状态后缀
_STATE_LABELS = {
    "queued": "排队中",
    "active": "发送中",
    "pausing": "暂停中",
    "paused": "已暂停",
    "resuming": "继续中",
    "done": "已完成",
    "failed": "失败",
    "cancelled": "已取消",
}

_STATE_COLORS = {
    "queued": "#6B7280",
    "active": "#1D4ED8",
    "pausing": "#B45309",
    "paused": "#B45309",
    "resuming": "#1D4ED8",
    "done": "#15803D",
    "failed": "#B91C1C",
    "cancelled": "#6B7280",
}


class DpuartRowActions(QWidget):
    """文件行尾的“发送”和“暂停/继续”按钮。"""

    send_clicked = pyqtSignal()
    pause_clicked = pyqtSignal()

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setObjectName("dpuartRowActions")
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(2)
        self.send_button = QPushButton("发送")
        self.send_button.setObjectName("rowAction")
        self.pause_button = QPushButton("暂停")
        self.pause_button.setObjectName("rowAction")
        for button in (self.send_button, self.pause_button):
            button.setFixedSize(38, 22)
            button.setAutoDefault(False)
            button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            layout.addWidget(button)
        self.send_button.clicked.connect(self.send_clicked.emit)
        self.pause_button.clicked.connect(self.pause_clicked.emit)

    def set_state(
        self,
        filename: str,
        state: Optional[str],
        can_send: bool,
        can_control: bool,
    ) -> None:
        """根据队列状态更新两个按钮的文字、可用性和提示。"""
        busy = state in ("queued", "active", "pausing", "paused", "resuming")
        self.send_button.setEnabled(bool(can_send) and not busy and state is None)
        if state is None:
            self.send_button.setToolTip(f"立即单独发送 {filename}；其他文件继续排队")
        elif state in ("done", "failed", "cancelled"):
            self.send_button.setToolTip(f"{filename} 本次已结束，等待当前批次结束")
        else:
            self.send_button.setToolTip(f"{filename} 正在发送队列中")

        if state in ("queued", "active", "pausing"):
            self.pause_button.setText("暂停")
            self.pause_button.setEnabled(bool(can_control) and state in ("queued", "active"))
            if state == "queued":
                self.pause_button.setToolTip(
                    f"暂停排队 {filename}；其他文件仍会继续发送"
                )
            else:
                self.pause_button.setToolTip(
                    f"暂停 {filename}；其他文件仍会继续发送"
                )
        elif state in ("paused", "resuming"):
            self.pause_button.setText("继续")
            self.pause_button.setEnabled(bool(can_control) and state == "paused")
            if state == "paused":
                self.pause_button.setToolTip(f"继续发送 {filename}")
            else:
                self.pause_button.setToolTip(f"{filename} 正在恢复发送")
        else:
            self.pause_button.setText("暂停")
            self.pause_button.setEnabled(False)
            self.pause_button.setToolTip("该文件当前没有可暂停的发送任务")


class QuickSendDock(QDockWidget):
    """文件列表 + 开始上传按钮的常驻面板。"""

    #: 勾选的文件（按列表顺序）
    send_requested = pyqtSignal(list)
    #: 单独发送某个文件
    file_send_requested = pyqtSignal(str)
    #: 暂停/继续某个文件的会话
    file_pause_requested = pyqtSignal(str)
    file_resume_requested = pyqtSignal(str)
    #: (完整列表, 未勾选的列表)，主窗口据此落盘
    state_changed = pyqtSignal(list, list)
    #: “更多…”打开完整的上传列表对话框
    more_requested = pyqtSignal()
    #: 切换到另一种协议（zmodem / dpuart），主窗口据此换入对应列表
    protocol_changed = pyqtSignal(str)

    def __init__(self, parent=None) -> None:
        super().__init__("快速发送", parent)
        self.setObjectName("quickSendDock")
        self.setAllowedAreas(Qt.DockWidgetArea.LeftDockWidgetArea
                             | Qt.DockWidgetArea.RightDockWidgetArea)
        self.setFeatures(
            QDockWidget.DockWidgetFeature.DockWidgetMovable
            | QDockWidget.DockWidgetFeature.DockWidgetClosable
            | QDockWidget.DockWidgetFeature.DockWidgetFloatable
        )
        self.setMinimumWidth(320)
        self.setAcceptDrops(True)
        self.paths: list[str] = []
        self._unchecked_keys: set[str] = set()
        #: 连接状态、整体忙碌状态、当前是否为 DPUART 多文件发送
        self._connected = True
        self._busy = False
        self._dpuart_batch_active = False
        self._job_states: dict[str, dict] = {}
        self._row_actions: dict[str, DpuartRowActions] = {}

        body = QWidget()
        layout = QVBoxLayout(body)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(6)

        top = QHBoxLayout()
        top.addWidget(QLabel("协议"))
        self.protocol_combo = QComboBox()
        self.protocol_combo.addItem("ZMODEM", "zmodem")
        self.protocol_combo.addItem("DPUART", "dpuart")
        self.protocol_combo.setToolTip(
            "选择快速发送使用的协议；ZMODEM 与 DPUART 各保存一份文件列表"
        )
        self.protocol_combo.currentIndexChanged.connect(self._on_protocol_changed)
        top.addWidget(self.protocol_combo, 1)
        layout.addLayout(top)

        self.list_widget = QTreeWidget()
        self.list_widget.setObjectName("quickSendList")
        self.list_widget.setColumnCount(2)
        self.list_widget.setHeaderHidden(True)
        self.list_widget.setRootIsDecorated(False)
        self.list_widget.setSelectionMode(
            QTreeWidget.SelectionMode.SingleSelection
        )
        self.list_widget.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        self.list_widget.setToolTip(
            "勾选要批量发送的文件；DPUART 模式下每行可以单独发送、暂停/继续。"
            "也可以把文件直接拖到这个列表里。"
        )
        header = self.list_widget.header()
        header.setStretchLastSection(False)
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Fixed)
        self.list_widget.setColumnWidth(1, 90)
        # 让拖放落到面板本身，由面板统一处理
        self.list_widget.setAcceptDrops(False)
        self.list_widget.viewport().setAcceptDrops(False)
        layout.addWidget(self.list_widget, 1)

        grid = QGridLayout()
        grid.setSpacing(4)
        add_btn = QPushButton("添加…")
        add_btn.setToolTip("选择要加入快速发送的文件")
        add_btn.clicked.connect(self._add_files)
        remove_btn = QPushButton("移除")
        remove_btn.clicked.connect(self._remove_selected)
        clear_btn = QPushButton("清空")
        clear_btn.clicked.connect(self._clear)
        self.select_all_button = QPushButton("全选")
        self.select_all_button.clicked.connect(self._toggle_all)
        up_btn = QPushButton("上移")
        up_btn.clicked.connect(lambda: self._move(-1))
        down_btn = QPushButton("下移")
        down_btn.clicked.connect(lambda: self._move(1))
        for col, btn in enumerate((add_btn, remove_btn, clear_btn)):
            grid.addWidget(btn, 0, col)
        for col, btn in enumerate((self.select_all_button, up_btn, down_btn)):
            grid.addWidget(btn, 1, col)
        for btn in (add_btn, remove_btn, clear_btn, self.select_all_button, up_btn, down_btn):
            btn.setMinimumHeight(26)
        layout.addLayout(grid)

        self.total_label = QLabel("列表为空")
        self.total_label.setObjectName("muted")
        self.total_label.setWordWrap(True)
        layout.addWidget(self.total_label)

        bottom = QHBoxLayout()
        self.start_button = QPushButton("开始上传")
        self.start_button.setObjectName("primary")
        self.start_button.setToolTip("立即发送勾选的文件（对端会自动接收）")
        self.start_button.setEnabled(False)
        self.start_button.clicked.connect(self._emit_send)
        self.more_button = QPushButton("更多…")
        self.more_button.setToolTip("打开完整的上传列表")
        self.more_button.clicked.connect(self.more_requested.emit)
        bottom.addWidget(self.start_button, 1)
        bottom.addWidget(self.more_button)
        layout.addLayout(bottom)

        self.setWidget(body)
        self.list_widget.itemChanged.connect(self._on_item_changed)
        self._update_protocol_hint()
        self._update_total()

    # ------------------------------------------------------------------
    # 协议
    # ------------------------------------------------------------------
    def current_protocol(self) -> str:
        return str(self.protocol_combo.currentData() or "zmodem")

    def set_protocol(self, protocol: str) -> None:
        """程序初始化时选择协议，不触发 protocol_changed。"""
        index = self.protocol_combo.findData(protocol)
        if index < 0:
            index = 0
        self.protocol_combo.blockSignals(True)
        self.protocol_combo.setCurrentIndex(index)
        self.protocol_combo.blockSignals(False)
        self._update_protocol_hint()
        self._refresh_row_actions()
        self._update_total()

    def _on_protocol_changed(self, _index: int = 0) -> None:
        self._update_protocol_hint()
        self._refresh_row_actions()
        self._update_total()
        self.protocol_changed.emit(self.current_protocol())

    def _update_protocol_hint(self) -> None:
        is_dpuart = self.current_protocol() == "dpuart"
        self.list_widget.setColumnHidden(1, not is_dpuart)
        if is_dpuart:
            self.start_button.setToolTip(
                "立即发送勾选的文件（对端开启自动接收或已点“接收 DPUART…”）；"
                "每行还可单独发送、暂停/继续"
            )
            self.more_button.setToolTip(
                "打开 DPUART 上传列表（管理多个文件与勾选）"
            )
        else:
            self.start_button.setToolTip("立即发送勾选的文件（对端会自动接收）")
            self.more_button.setToolTip(
                "打开 ZMODEM 上传列表（可设置远端启动命令）"
            )

    # ------------------------------------------------------------------
    # 运行状态 / 每个文件的发送状态
    # ------------------------------------------------------------------
    def set_runtime_state(
        self, connected: bool, busy: bool, dpuart_batch_active: bool
    ) -> None:
        """主窗口状态变化时调用：决定逐文件按钮和“开始上传”是否可用。"""
        connected = bool(connected)
        busy = bool(busy)
        dpuart_batch_active = bool(dpuart_batch_active)
        if (
            connected == self._connected
            and busy == self._busy
            and dpuart_batch_active == self._dpuart_batch_active
        ):
            return
        self._connected = connected
        self._busy = busy
        self._dpuart_batch_active = dpuart_batch_active
        self._refresh_row_actions()
        self._update_total()

    def set_send_enabled(self, enabled: bool) -> None:
        """兼容旧调用：用“是否允许发送”设置连接状态。"""
        self._connected = bool(enabled)
        self._busy = False
        self._dpuart_batch_active = False
        self._refresh_row_actions()
        self._update_total()

    def set_job_states(self, states: dict[str, dict]) -> None:
        """接收 DPUART 发送器快照（路径键由 file_key 统一生成）。"""
        new_states = dict(states or {})
        if new_states == self._job_states:
            return
        old_ui = {
            key: (value.get("state"), value.get("error"))
            for key, value in self._job_states.items()
        }
        new_ui = {
            key: (value.get("state"), value.get("error"))
            for key, value in new_states.items()
        }
        self._job_states = new_states
        # 进度字节数每次都在变，但列表只显示状态和错误；只有这些变化才重绘。
        if old_ui != new_ui:
            self._refresh_row_actions()
            self._update_total()

    def job_state(self, path: str) -> Optional[str]:
        info = self._job_states.get(file_key(path))
        return str(info.get("state")) if info else None

    def _can_use_list(self, protocol: Optional[str] = None) -> bool:
        protocol = protocol or self.current_protocol()
        if not self._connected:
            return False
        if not self._busy:
            return True
        return bool(
            protocol == "dpuart" and self._dpuart_batch_active
        )

    # ------------------------------------------------------------------
    # 数据
    # ------------------------------------------------------------------
    def set_files(self, paths: Iterable[str], unchecked: Optional[Iterable[str]] = None) -> None:
        """整体替换列表内容（打开对话框保存后同步用）。"""
        self._unchecked_keys = {file_key(p) for p in (unchecked or ())}
        self.paths = []
        self._row_actions.clear()
        with QSignalBlocker(self.list_widget):
            self.list_widget.clear()
            for path in paths:
                self._append(path)
        self._refresh_row_actions()
        self._update_total()

    def checked_paths(self) -> list[str]:
        """按列表顺序返回勾选的文件。"""
        result: list[str] = []
        for row in range(self.list_widget.topLevelItemCount()):
            item = self.list_widget.topLevelItem(row)
            if item.checkState(0) != Qt.CheckState.Checked:
                continue
            path = item.data(0, Qt.ItemDataRole.UserRole)
            if path:
                result.append(str(path))
        return result

    def unchecked_paths(self) -> list[str]:
        result: list[str] = []
        for row in range(self.list_widget.topLevelItemCount()):
            item = self.list_widget.topLevelItem(row)
            if item.checkState(0) == Qt.CheckState.Checked:
                continue
            path = item.data(0, Qt.ItemDataRole.UserRole)
            if path:
                result.append(str(path))
        return result

    # ------------------------------------------------------------------
    # 列表操作
    # ------------------------------------------------------------------
    def _display_base(self, path: str) -> str:
        try:
            size = os.path.getsize(path)
        except OSError:
            size = 0
        return f"{os.path.basename(path)}  ({human_size(size)})"

    def _append(self, path: str) -> None:
        if not os.path.isfile(path) or path in self.paths:
            return
        try:
            size = os.path.getsize(path)
        except OSError:
            return
        self.paths.append(path)
        base_text = f"{os.path.basename(path)}  ({human_size(size)})"
        item = QTreeWidgetItem([base_text, ""])
        item.setData(0, Qt.ItemDataRole.UserRole, path)
        item.setData(0, _BASE_TEXT_ROLE, base_text)
        item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
        state = (Qt.CheckState.Unchecked if file_key(path) in self._unchecked_keys
                 else Qt.CheckState.Checked)
        item.setCheckState(0, state)
        item.setToolTip(0, path)
        self.list_widget.addTopLevelItem(item)

        actions = DpuartRowActions(self.list_widget)
        actions.send_clicked.connect(
            lambda _=False, p=path: self.file_send_requested.emit(p)
        )
        actions.pause_clicked.connect(
            lambda _=False, p=path: self._on_row_pause(p)
        )
        self.list_widget.setItemWidget(item, 1, actions)
        self._row_actions[file_key(path)] = actions
        self._set_row_state(item, path)

    def _set_row_state(self, item: QTreeWidgetItem, path: str) -> None:
        """刷新单行的文字、颜色、提示和行尾按钮。"""
        key = file_key(path)
        info = self._job_states.get(key) or {}
        state = info.get("state")
        is_dpuart = self.current_protocol() == "dpuart"
        base_text = item.data(0, _BASE_TEXT_ROLE) or self._display_base(path)
        # 状态不拼到文件名后面，避免 320px 宽的面板把文件名和大小挤掉；
        # 状态通过颜色、按钮文字（暂停/继续）和提示显示。
        text = base_text
        tooltip = path
        if state:
            tooltip += f"\n状态：{_STATE_LABELS.get(str(state), str(state))}"
            error = str(info.get("error") or "")
            if error:
                tooltip += f"\n{error}"
        color = _STATE_COLORS.get(str(state)) if is_dpuart and state else None
        with QSignalBlocker(self.list_widget):
            item.setText(0, text)
            item.setToolTip(0, tooltip)
            item.setForeground(0, QBrush(QColor(color)) if color else QBrush())

        actions = self._row_actions.get(key)
        if actions is not None:
            can_send = self._can_use_list("dpuart")
            can_control = bool(
                is_dpuart and self._connected and self._dpuart_batch_active
            )
            actions.set_state(
                os.path.basename(path), str(state) if state else None,
                can_send, can_control,
            )

    def _refresh_row_actions(self) -> None:
        for row in range(self.list_widget.topLevelItemCount()):
            item = self.list_widget.topLevelItem(row)
            path = item.data(0, Qt.ItemDataRole.UserRole)
            if path:
                self._set_row_state(item, str(path))

    def _add_files(self) -> None:
        files, _ = QFileDialog.getOpenFileNames(self, "选择要快速发送的文件", "",
                                                "所有文件 (*.*)")
        if not files:
            return
        self._append_many(files)

    def _append_many(self, paths: Iterable[str]) -> None:
        with QSignalBlocker(self.list_widget):
            for path in paths:
                self._append(path)
        self._refresh_row_actions()
        self._update_total()
        self._emit_state()

    def _remove_selected(self) -> None:
        item = self.list_widget.currentItem()
        if item is None:
            return
        row = self.list_widget.indexOfTopLevelItem(item)
        if row < 0:
            return
        path = item.data(0, Qt.ItemDataRole.UserRole)
        if path and file_key(str(path)) in self._job_states:
            QMessageBox.information(
                self, "快速发送",
                "这个文件正在发送、排队或已暂停，请先完成整个批次或取消传输后再移除。",
            )
            return
        self.list_widget.takeTopLevelItem(row)
        if path:
            self._row_actions.pop(file_key(str(path)), None)
        del self.paths[row]
        self._update_total()
        self._emit_state()

    def _clear(self) -> None:
        active = any(
            file_key(path) in self._job_states for path in self.paths
        )
        if active:
            QMessageBox.information(
                self, "快速发送",
                "当前还有文件在发送、排队或已暂停，请先完成整个批次或取消传输后再清空。",
            )
            return
        with QSignalBlocker(self.list_widget):
            self.list_widget.clear()
        self._row_actions.clear()
        self.paths.clear()
        self._update_total()
        self._emit_state()

    def _toggle_all(self) -> None:
        checked = self.checked_paths()
        state = (Qt.CheckState.Unchecked if checked and len(checked) == len(self.paths)
                 else Qt.CheckState.Checked)
        with QSignalBlocker(self.list_widget):
            for row in range(self.list_widget.topLevelItemCount()):
                self.list_widget.topLevelItem(row).setCheckState(0, state)
        self._update_total()
        self._emit_state()

    def _move(self, delta: int) -> None:
        item = self.list_widget.currentItem()
        if item is None:
            return
        row = self.list_widget.indexOfTopLevelItem(item)
        target = row + delta
        if row < 0 or target < 0 or target >= len(self.paths):
            return
        self.paths[row], self.paths[target] = self.paths[target], self.paths[row]
        taken = self.list_widget.takeTopLevelItem(row)
        if taken is not None:
            self.list_widget.insertTopLevelItem(target, taken)
            self.list_widget.setCurrentItem(taken)
        self._emit_state()

    def _on_row_pause(self, path: str) -> None:
        state = self.job_state(path)
        if state == "paused":
            self.file_resume_requested.emit(path)
        elif state in ("queued", "active"):
            self.file_pause_requested.emit(path)

    # ------------------------------------------------------------------
    # 状态
    # ------------------------------------------------------------------
    def _on_item_changed(self, *_args) -> None:
        self._update_total()
        self._emit_state()

    def _emit_state(self) -> None:
        self._unchecked_keys = {file_key(p) for p in self.unchecked_paths()}
        self.state_changed.emit(list(self.paths), self.unchecked_paths())

    def _emit_send(self) -> None:
        self.send_requested.emit(self.checked_paths())

    def _update_total(self) -> None:
        checked = self.checked_paths()
        total_all = 0
        for path in self.paths:
            try:
                total_all += os.path.getsize(path)
            except OSError:
                continue
        total_checked = 0
        for path in checked:
            try:
                total_checked += os.path.getsize(path)
            except OSError:
                continue
        if not self.paths:
            text = "列表为空，点“添加…”或把文件拖到这里"
        elif len(checked) == len(self.paths):
            text = f"共 {len(self.paths)} 个文件，合计 {human_size(total_all)}"
        else:
            text = (f"共 {len(self.paths)} 个文件，已勾选 {len(checked)} 个，"
                    f"合计 {human_size(total_checked)}")

        if self.current_protocol() == "dpuart" and self._job_states:
            values = [info.get("state") for info in self._job_states.values()]
            active = sum(
                1 for state in values
                if state in ("active", "pausing", "resuming")
            )
            queued = values.count("queued")
            paused = values.count("paused")
            failed = values.count("failed")
            parts = []
            if active:
                parts.append(f"发送中 {active}")
            if queued:
                parts.append(f"排队 {queued}")
            if paused:
                parts.append(f"已暂停 {paused}")
            if failed:
                parts.append(f"失败 {failed}")
            if parts:
                text += "；" + "，".join(parts)

        self.total_label.setText(text)
        can_start = self._can_use_list()
        if (
            can_start
            and self.current_protocol() == "dpuart"
            and self._dpuart_batch_active
        ):
            # 当前批次进行中时，“开始上传”只负责把新勾选的文件追加进队列
            pending = [
                path for path in checked
                if file_key(path) not in self._job_states
            ]
            can_start = bool(pending)
        self.start_button.setEnabled(can_start and bool(checked))
        all_checked = bool(checked) and len(checked) == len(self.paths)
        self.select_all_button.setText("全不选" if all_checked else "全选")

    # ------------------------------------------------------------------
    # 拖放
    # ------------------------------------------------------------------
    @staticmethod
    def _dropped_files(mime) -> list[str]:
        if not mime.hasUrls():
            return []
        result = []
        for url in mime.urls():
            if url.isLocalFile() and os.path.isfile(url.toLocalFile()):
                result.append(os.path.normpath(url.toLocalFile()))
        return result

    def dragEnterEvent(self, event) -> None:  # noqa: N802 - Qt 接口
        if self._dropped_files(event.mimeData()):
            event.acceptProposedAction()
        else:
            event.ignore()

    def dropEvent(self, event) -> None:  # noqa: N802 - Qt 接口
        files = self._dropped_files(event.mimeData())
        if files:
            self._append_many(files)
            event.acceptProposedAction()
        else:
            event.ignore()
