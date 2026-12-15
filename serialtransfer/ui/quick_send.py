"""主窗口右侧常驻的“快速发送”面板。

支持在 ZMODEM 与 DPUART 之间切换，两种协议各自保存一份文件列表和勾选状态；
面板与对应协议的“上传列表…”对话框共用数据，选好文件点一下就发送。
"""

from __future__ import annotations

import os
from typing import Iterable, Optional

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtWidgets import (
    QComboBox,
    QDockWidget,
    QFileDialog,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from ..core.common import file_key, human_size


class QuickSendDock(QDockWidget):
    """文件列表 + 开始上传按钮的常驻面板。"""

    #: 勾选的文件（按列表顺序）
    send_requested = pyqtSignal(list)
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
        self.setMinimumWidth(280)
        self.setAcceptDrops(True)
        self.paths: list[str] = []
        self._unchecked_keys: set[str] = set()
        #: 是否允许发送（未连接串口时由主窗口置为 False）
        self._send_allowed = True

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

        self.list_widget = QListWidget()
        self.list_widget.setSelectionMode(QListWidget.SelectionMode.SingleSelection)
        self.list_widget.setToolTip(
            "勾选要发送的文件（可多选）；也可以把文件直接拖到这个列表里"
        )
        self.list_widget.setObjectName("quickSendList")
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

    def _on_protocol_changed(self, _index: int = 0) -> None:
        self._update_protocol_hint()
        self.protocol_changed.emit(self.current_protocol())

    def _update_protocol_hint(self) -> None:
        if self.current_protocol() == "dpuart":
            self.start_button.setToolTip(
                "立即发送勾选的文件（对端开启自动接收或已点“接收 DPUART…”）"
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
    # 数据
    # ------------------------------------------------------------------
    def set_files(self, paths: Iterable[str], unchecked: Optional[Iterable[str]] = None) -> None:
        """整体替换列表内容（打开对话框保存后同步用）。"""
        self._unchecked_keys = {file_key(p) for p in (unchecked or ())}
        self.paths = []
        self.list_widget.blockSignals(True)
        self.list_widget.clear()
        for path in paths:
            self._append(path)
        self.list_widget.blockSignals(False)
        self._update_total()

    def checked_paths(self) -> list[str]:
        """按列表顺序返回勾选的文件。"""
        result: list[str] = []
        for row in range(self.list_widget.count()):
            item = self.list_widget.item(row)
            if item.checkState() != Qt.CheckState.Checked:
                continue
            path = item.data(Qt.ItemDataRole.UserRole)
            if path:
                result.append(str(path))
        return result

    def unchecked_paths(self) -> list[str]:
        result: list[str] = []
        for row in range(self.list_widget.count()):
            item = self.list_widget.item(row)
            if item.checkState() == Qt.CheckState.Checked:
                continue
            path = item.data(Qt.ItemDataRole.UserRole)
            if path:
                result.append(str(path))
        return result

    # ------------------------------------------------------------------
    # 列表操作
    # ------------------------------------------------------------------
    def _append(self, path: str) -> None:
        if not os.path.isfile(path) or path in self.paths:
            return
        try:
            size = os.path.getsize(path)
        except OSError:
            return
        self.paths.append(path)
        item = QListWidgetItem(f"{os.path.basename(path)}  ({human_size(size)})")
        item.setData(Qt.ItemDataRole.UserRole, path)
        item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
        state = (Qt.CheckState.Unchecked if file_key(path) in self._unchecked_keys
                 else Qt.CheckState.Checked)
        item.setCheckState(state)
        item.setToolTip(path)
        self.list_widget.addItem(item)

    def _add_files(self) -> None:
        files, _ = QFileDialog.getOpenFileNames(self, "选择要快速发送的文件", "",
                                                "所有文件 (*.*)")
        if not files:
            return
        self._append_many(files)

    def _append_many(self, paths: Iterable[str]) -> None:
        self.list_widget.blockSignals(True)
        for path in paths:
            self._append(path)
        self.list_widget.blockSignals(False)
        self._update_total()
        self._emit_state()

    def _remove_selected(self) -> None:
        row = self.list_widget.currentRow()
        if row < 0:
            return
        self.list_widget.takeItem(row)
        del self.paths[row]
        self._update_total()
        self._emit_state()

    def _clear(self) -> None:
        self.list_widget.blockSignals(True)
        self.list_widget.clear()
        self.list_widget.blockSignals(False)
        self.paths.clear()
        self._update_total()
        self._emit_state()

    def _toggle_all(self) -> None:
        checked = self.checked_paths()
        state = (Qt.CheckState.Unchecked if checked and len(checked) == len(self.paths)
                 else Qt.CheckState.Checked)
        self.list_widget.blockSignals(True)
        for row in range(self.list_widget.count()):
            self.list_widget.item(row).setCheckState(state)
        self.list_widget.blockSignals(False)
        self._update_total()
        self._emit_state()

    def _move(self, delta: int) -> None:
        row = self.list_widget.currentRow()
        target = row + delta
        if row < 0 or target < 0 or target >= len(self.paths):
            return
        self.paths[row], self.paths[target] = self.paths[target], self.paths[row]
        item = self.list_widget.takeItem(row)
        self.list_widget.insertItem(target, item)
        self.list_widget.setCurrentRow(target)
        self._emit_state()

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
        self.total_label.setText(text)
        self.start_button.setEnabled(self._send_allowed and bool(checked))
        all_checked = bool(checked) and len(checked) == len(self.paths)
        self.select_all_button.setText("全不选" if all_checked else "全选")

    def set_send_enabled(self, enabled: bool) -> None:
        """连接状态变化时由主窗口调用：未连接时不让点“开始上传”。"""
        self._send_allowed = bool(enabled)
        self._update_total()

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
