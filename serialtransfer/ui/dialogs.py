"""各种对话框：串口设置、传输进度、ZMODEM 上传列表、TFTP、选项。"""

from __future__ import annotations

import os
import time
from typing import Iterable, Optional

from PyQt6.QtCore import Qt, QUrl, pyqtSignal
from PyQt6.QtGui import QColor, QDesktopServices, QFont, QIntValidator
from PyQt6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QSpinBox,
    QTabWidget,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)

from ..core.common import (
    Progress,
    TransferResult,
    average_speed,
    file_key,
    format_duration,
    format_eta,
    human_size,
    human_speed,
)
from ..core.protocols.tftp import TFTPServer
from ..core.serial_transport import (
    MAX_BAUDRATE,
    MIN_BAUDRATE,
    STANDARD_BAUDRATES,
    SerialConfig,
    available_ports,
    validate_baudrate,
)
from .aliases import prompt_alias


class SerialSettingsDialog(QDialog):
    def __init__(self, config: SerialConfig, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("串口设置")
        self.setMinimumWidth(420)
        self._config = config
        layout = QVBoxLayout(self)
        form = QFormLayout()
        form.setLabelAlignment(Qt.AlignmentFlag.AlignRight)

        port_row = QHBoxLayout()
        self.port_combo = QComboBox()
        self.port_combo.setMinimumWidth(260)
        self.refresh_button = QPushButton("刷新")
        self.refresh_button.clicked.connect(self.refresh_ports)
        port_row.addWidget(self.port_combo, 1)
        port_row.addWidget(self.refresh_button)
        form.addRow("串口", port_row)

        self.baud_combo = QComboBox()
        self.baud_combo.setEditable(True)
        self.baud_combo.setValidator(QIntValidator(MIN_BAUDRATE, MAX_BAUDRATE, self))
        self.baud_combo.setToolTip(
            f"{MIN_BAUDRATE} ～ {MAX_BAUDRATE:,} bps，可直接输入"
        )
        for baud in STANDARD_BAUDRATES:
            self.baud_combo.addItem(str(baud))
        self.baud_combo.setCurrentText(str(config.baudrate))
        form.addRow("波特率", self.baud_combo)

        self.databits_combo = QComboBox()
        for value in (5, 6, 7, 8):
            self.databits_combo.addItem(str(value), value)
        self.databits_combo.setCurrentText(str(config.bytesize))
        form.addRow("数据位", self.databits_combo)

        self.parity_combo = QComboBox()
        for label, value in (("无 (None)", "N"), ("偶校验 (Even)", "E"), ("奇校验 (Odd)", "O"),
                             ("Mark", "M"), ("Space", "S")):
            self.parity_combo.addItem(label, value)
        index = self.parity_combo.findData(config.parity.upper())
        self.parity_combo.setCurrentIndex(max(0, index))
        form.addRow("校验位", self.parity_combo)

        self.stopbits_combo = QComboBox()
        for label, value in (("1", 1.0), ("1.5", 1.5), ("2", 2.0)):
            self.stopbits_combo.addItem(label, value)
        index = self.stopbits_combo.findData(float(config.stopbits))
        self.stopbits_combo.setCurrentIndex(max(0, index))
        form.addRow("停止位", self.stopbits_combo)

        self.flow_combo = QComboBox()
        for label, value in (("无", "none"), ("硬件 RTS/CTS", "rtscts"),
                             ("软件 XON/XOFF", "xonxoff")):
            self.flow_combo.addItem(label, value)
        index = self.flow_combo.findData(config.flow)
        self.flow_combo.setCurrentIndex(max(0, index))
        form.addRow("流控制", self.flow_combo)

        self.dtr_check = QCheckBox("打开串口时拉高 DTR")
        self.dtr_check.setChecked(bool(config.dtr if config.dtr is not None else True))
        self.rts_check = QCheckBox("打开串口时拉高 RTS")
        self.rts_check.setChecked(bool(config.rts if config.rts is not None else True))
        form.addRow("", self.dtr_check)
        form.addRow("", self.rts_check)
        layout.addLayout(form)

        hint = QLabel(
            "提示：CH340 通常使用 115200 8N1、无流控制，最高约 2 Mbps；"
            "15 Mbps 需要串口芯片和驱动支持。修改设置后需重新连接生效。"
        )
        hint.setObjectName("hint")
        hint.setWordWrap(True)
        layout.addWidget(hint)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok |
                                   QDialogButtonBox.StandardButton.Cancel)
        buttons.button(QDialogButtonBox.StandardButton.Ok).setText("确定")
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")
        buttons.accepted.connect(self._on_accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.refresh_ports()
        self._select_port(config.port)

    def refresh_ports(self) -> None:
        current = self.port_combo.currentData() or self._config.port
        self.port_combo.clear()
        ports = available_ports()
        for device, desc in ports:
            self.port_combo.addItem(f"{device}  —  {desc}", device)
        if current and self.port_combo.findData(current) < 0:
            self.port_combo.addItem(f"{current}  —  当前保存（未检测到）", current)
        if not ports and not current:
            self.port_combo.addItem("未检测到串口", "")
        self._select_port(current)

    def _select_port(self, device: str) -> None:
        index = self.port_combo.findData(device)
        if index >= 0:
            self.port_combo.setCurrentIndex(index)

    def _on_accept(self) -> None:
        if not self.port_combo.currentData():
            QMessageBox.warning(self, "串口设置", "请先选择一个串口。")
            return
        try:
            baud = int(self.baud_combo.currentText())
        except ValueError:
            QMessageBox.warning(self, "串口设置", "请输入有效的波特率。")
            return
        try:
            validate_baudrate(baud)
        except ValueError as exc:
            QMessageBox.warning(self, "串口设置", str(exc))
            return
        self.accept()

    def get_config(self) -> SerialConfig:
        baud = validate_baudrate(int(self.baud_combo.currentText()))
        return SerialConfig(
            port=self.port_combo.currentData() or "",
            baudrate=baud,
            bytesize=int(self.databits_combo.currentData()),
            parity=self.parity_combo.currentData(),
            stopbits=float(self.stopbits_combo.currentData()),
            flow=self.flow_combo.currentData(),
            dtr=self.dtr_check.isChecked(),
            rts=self.rts_check.isChecked(),
        )


class TransferDialog(QDialog):
    """非模态传输进度窗口。"""

    def __init__(self, title: str, parent=None, destination: str = "") -> None:
        super().__init__(parent)
        self.title_text = title
        self.setWindowTitle(title)
        self.setModal(False)
        self.setMinimumWidth(540)
        self.setWindowFlag(Qt.WindowType.WindowContextHelpButtonHint, False)
        self.worker = None
        self.running = False
        self._saw_result = False
        self.paused = False
        self.destination = destination
        self._pause_label = "暂停"
        self._resume_label = "继续"

        layout = QVBoxLayout(self)
        layout.setSpacing(10)
        self.file_label = QLabel("准备传输…")
        font = QFont()
        font.setPointSize(10)
        font.setBold(True)
        self.file_label.setFont(font)
        self.file_label.setWordWrap(True)
        layout.addWidget(self.file_label)

        self.protocol_label = QLabel("协议：—")
        self.protocol_label.setObjectName("muted")
        self.protocol_label.setWordWrap(True)
        layout.addWidget(self.protocol_label)

        self.status_label = QLabel("")
        self.status_label.setObjectName("muted")
        self.status_label.setWordWrap(True)
        layout.addWidget(self.status_label)

        self.path_label = QLabel("")
        self.path_label.setObjectName("muted")
        self.path_label.setWordWrap(True)
        self.path_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.path_label.setVisible(bool(destination))
        if destination:
            self.path_label.setText(f"保存位置：{destination}")

        path_row = QHBoxLayout()
        path_row.setContentsMargins(0, 0, 0, 0)
        path_row.addWidget(self.path_label, 1)
        self.open_dir_button = QPushButton("打开文件夹")
        self.open_dir_button.setToolTip("在资源管理器中打开保存位置")
        self.open_dir_button.setEnabled(False)
        self.open_dir_button.clicked.connect(self._open_destination)
        self.change_dir_button = QPushButton("更改…")
        self.change_dir_button.setToolTip(
            "换一个接收目录；已经接收中的文件不受影响，之后到达的文件保存到新目录"
        )
        self.change_dir_button.setVisible(False)
        self.change_dir_button.clicked.connect(self._change_destination)
        path_row.addWidget(self.open_dir_button)
        path_row.addWidget(self.change_dir_button)
        path_row.setEnabled(bool(destination))
        self.open_dir_button.setVisible(bool(destination))
        self.path_row = path_row
        layout.addLayout(path_row)

        self.progress = QProgressBar()
        self.progress.setRange(0, 1000)
        self.progress.setValue(0)
        layout.addWidget(self.progress)

        info_row = QHBoxLayout()
        self.speed_label = QLabel("")
        self.speed_label.setObjectName("muted")
        self.eta_label = QLabel("")
        self.eta_label.setObjectName("muted")
        info_row.addWidget(self.speed_label)
        info_row.addStretch(1)
        info_row.addWidget(self.eta_label)
        layout.addLayout(info_row)

        button_row = QHBoxLayout()
        button_row.addStretch(1)
        self.pause_button = QPushButton("暂停")
        self.pause_button.setToolTip(
            "暂停后传输停在当前数据块，对端重试时自动应答；"
            "点“继续”从当前位置接着传。接收方向由对端发送，暂不支持暂停。"
        )
        self.pause_button.setVisible(False)
        self.pause_button.clicked.connect(self._toggle_pause)
        button_row.addWidget(self.pause_button)
        self.button = QPushButton("取消")
        self.button.setObjectName("danger")
        self.button.clicked.connect(self._cancel_or_close)
        button_row.addWidget(self.button)
        layout.addLayout(button_row)

    def bind(self, worker) -> None:
        self.worker = worker
        self.running = True
        worker.progress.connect(self._on_progress)
        worker.succeeded.connect(self._on_success)
        worker.failed.connect(self._on_failed)
        worker.cancelled.connect(self._on_cancelled)
        if hasattr(worker, "pause_ready"):
            worker.pause_ready.connect(self._on_pause_ready)
        session = getattr(worker, "session", None)
        protocol = str(getattr(session, "name", "") or self.title_text).strip()
        self.protocol_label.setText(f"协议：{protocol or self.title_text}")
        mutable = bool(getattr(session, "destination_mutable", False))
        self.change_dir_button.setVisible(mutable and bool(self.destination))
        self.change_dir_button.setEnabled(mutable and bool(self.destination))
        self.open_dir_button.setEnabled(bool(self.destination))
        pausable = bool(getattr(session, "supports_pause", False))
        self.paused = False
        self._pause_label = str(getattr(session, "pause_label", "暂停"))
        self._resume_label = str(getattr(session, "resume_label", "继续"))
        self.pause_button.setVisible(pausable)
        self.pause_button.setEnabled(pausable)
        self.pause_button.setText(self._pause_label)
        pause_tooltip = getattr(session, "pause_tooltip", None)
        if pause_tooltip:
            self.pause_button.setToolTip(str(pause_tooltip))
        elif hasattr(session, "on_pause_ready"):
            self.pause_button.setToolTip(
                "DPUART：暂停并得到对端确认后可以断开串口；"
                "重新连接后点“继续”，从断点接着传。"
            )

    def start(self) -> None:
        self.show()
        self.raise_()
        self.activateWindow()

    def _on_progress(self, progress: Progress) -> None:
        if self.paused:
            return
        if progress.filename and progress.filename != self.file_label.text():
            suffix = ""
            if progress.count > 1:
                suffix = f"  （第 {progress.index}/{progress.count} 个）"
            self.file_label.setText(progress.filename + suffix)
        if progress.total > 0:
            self.progress.setRange(0, 1000)
            self.progress.setValue(int(progress.percent * 10))
        else:
            self.progress.setRange(0, 0)
        self.status_label.setText(progress.message or "传输中…")
        self.speed_label.setText(human_speed(progress.bytes_per_second) if progress.bytes_per_second else "")
        if progress.total > 0:
            self.eta_label.setText(
                f"{human_size(progress.transferred)} / {human_size(progress.total)}"
                f"    剩余 {format_eta(progress.transferred, progress.total, progress.bytes_per_second)}"
            )
        else:
            self.eta_label.setText(f"已接收 {human_size(progress.transferred)}")

    def _on_success(self, result: TransferResult) -> None:
        self._finish()
        self.progress.setRange(0, 1000)
        self.progress.setValue(1000)
        self.status_label.setStyleSheet("")
        self.status_label.setText(result.message or "传输完成")
        self.file_label.setText("传输完成")
        if result.files and self.destination:
            shown = result.files[0] if len(result.files) == 1 else os.path.dirname(result.files[0])
            self.destination = shown if len(result.files) == 1 else os.path.dirname(result.files[0])
            self.path_label.setText(f"已保存：{shown}")
            self.path_label.setToolTip("\n".join(result.files))
            self.path_label.setVisible(True)
            self.path_row.setEnabled(True)
            self.open_dir_button.setVisible(True)
            self.open_dir_button.setEnabled(True)
        self.speed_label.setText(f"共 {human_size(result.bytes_transferred)}")
        speed = average_speed(result)
        summary = []
        if result.duration > 0:
            summary.append(f"用时 {format_duration(result.duration)}")
        if speed > 0:
            summary.append(f"平均 {human_speed(speed)}")
        if result.frame_errors is not None:
            summary.append(f"数据帧错误 {result.frame_errors} 次")
        self.eta_label.setText("    ".join(summary))
        self.change_dir_button.setEnabled(False)
        self._set_close_button()

    def _on_failed(self, message: str) -> None:
        self._finish()
        self.progress.setRange(0, 1000)
        self.status_label.setStyleSheet("color: #B91C1C;")
        self.status_label.setText(f"传输失败：{message}")
        self.file_label.setText("传输失败")
        self._set_close_button()

    def _on_cancelled(self) -> None:
        self._finish()
        self.status_label.setStyleSheet("color: #B45309;")
        self.status_label.setText("传输已取消")
        self.file_label.setText("已取消")
        self._set_close_button()

    def _set_close_button(self) -> None:
        self.button.setObjectName("")
        self.button.setText("关闭")
        self.button.setEnabled(True)
        self.button.style().unpolish(self.button)
        self.button.style().polish(self.button)

    def _open_destination(self) -> None:
        target = self.destination
        if target and os.path.isfile(target):
            target = os.path.dirname(target)
        if target and os.path.isdir(target):
            QDesktopServices.openUrl(QUrl.fromLocalFile(target))

    def _change_destination(self) -> None:
        session = getattr(self.worker, "session", None)
        if session is None or not getattr(session, "destination_mutable", False):
            return
        start = self.destination or getattr(session, "directory", "") or ""
        if start and os.path.isfile(start):
            start = os.path.dirname(start)
        directory = QFileDialog.getExistingDirectory(self, "选择接收目录", start)
        if not directory:
            return
        try:
            applied = session.set_destination(directory)
        except OSError as exc:
            QMessageBox.warning(self, "更改保存位置", f"无法使用该目录：{exc}")
            return
        self.destination = applied
        self.path_label.setText(f"保存位置：{applied}（之后到达的文件保存到这里）")
        self.path_label.setVisible(True)
        self.path_row.setEnabled(True)
        self.open_dir_button.setEnabled(True)

    def _finish(self) -> None:
        self.running = False
        self.paused = False
        self._saw_result = True
        self.pause_button.setEnabled(False)
        self.pause_button.setVisible(False)
        self.button.setEnabled(True)
        self.button.style().unpolish(self.button)
        self.button.style().polish(self.button)

    def _on_pause_ready(self, ready: bool) -> None:
        """DPUART 暂停握手完成：此时断开串口不会中断传输。"""
        if self.running and ready and self.paused:
            self.status_label.setText(
                f"已暂停（可断开串口；重新连接后点“{self._resume_label}”）"
            )

    def set_pause_hint(self, text: str) -> None:
        if self.running:
            self.status_label.setText(text)

    def _toggle_pause(self) -> None:
        if not self.running or self.worker is None:
            return
        if self.paused:
            self.worker.resume()
            self.paused = False
            self.pause_button.setText(self._pause_label)
            self.status_label.setText("继续传输…")
        elif self.worker.pause():
            self.paused = True
            self.pause_button.setText(self._resume_label)
            self.status_label.setText("已暂停（正在等待当前数据块完成）")

    def _cancel_or_close(self) -> None:
        if self.running:
            self.pause_button.setEnabled(False)
            self.button.setEnabled(False)
            self.button.setText("正在取消…")
            self.status_label.setText("正在取消，请稍候…")
            if self.worker is not None:
                self.worker.cancel()
        else:
            self.accept()

    def closeEvent(self, event) -> None:
        if self.running:
            self._cancel_or_close()
            event.ignore()
        else:
            event.accept()


def _file_key(path: str) -> str:
    """用于比对“同一个文件”的键：绝对路径、忽略大小写。"""
    return file_key(path)


class ZmodemUploadDialog(QDialog):
    """ZMODEM / DPUART 共用的上传列表对话框。"""

    def __init__(self, paths: list[str], remote_command: str, parent=None,
                 unchecked: Optional[Iterable[str]] = None,
                 protocol: str = "zmodem",
                 aliases: Optional[dict[str, str]] = None) -> None:
        super().__init__(parent)
        path_list = list(paths)
        self.protocol = protocol if protocol in ("zmodem", "dpuart") else "zmodem"
        self.display_name = "DPUART" if self.protocol == "dpuart" else "ZMODEM"
        self.setWindowTitle(f"{self.display_name} 上传列表")
        self.setMinimumSize(660, 460)
        self.setWindowFlag(Qt.WindowType.WindowContextHelpButtonHint, False)
        self.setAcceptDrops(True)
        self.paths: list[str] = []
        self.selected: list[str] = []
        self.remote_command = remote_command
        # 点“开始上传”为 True；只点“确定”为 False（只保存列表和勾选，不发送）
        self.start_transfer = False
        # 上次被取消勾选的文件：再次打开窗口时保持未勾选，新加入的文件默认勾选
        self._unchecked_keys: set[str] = {_file_key(p) for p in (unchecked or ())}
        #: file_key -> 别名（显示在列表中，并作为接收端保存的文件名）
        self._aliases: dict[str, str] = {}
        allowed_keys = {_file_key(path) for path in path_list}
        for value_path, value_alias in (aliases or {}).items():
            key = _file_key(str(value_path))
            alias = str(value_alias).strip()
            if key in allowed_keys and alias:
                self._aliases[key] = alias

        layout = QVBoxLayout(self)
        title = QLabel("待上传文件（勾选后按列表顺序发送）")
        title.setObjectName("statusStrong")
        layout.addWidget(title)

        body = QHBoxLayout()
        self.list_widget = QListWidget()
        self.list_widget.setSelectionMode(QListWidget.SelectionMode.SingleSelection)
        self.list_widget.setToolTip("点复选框选择要发送的文件；不勾选的文件不会发送")
        body.addWidget(self.list_widget, 1)

        buttons = QVBoxLayout()
        add_btn = QPushButton("添加文件…")
        add_btn.clicked.connect(self._add_files)
        self.alias_button = QPushButton("别名…")
        self.alias_button.setToolTip(
            "给选中的文件起别名，用来区分同名文件；也可以双击列表项设置。"
            "别名会作为接收端保存的文件名"
        )
        self.alias_button.setEnabled(False)
        self.alias_button.clicked.connect(self._edit_selected_alias)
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
        for btn in (add_btn, self.alias_button, remove_btn, clear_btn,
                    self.select_all_button, up_btn, down_btn):
            btn.setMinimumWidth(96)
            buttons.addWidget(btn)
        buttons.addStretch(1)
        body.addLayout(buttons)
        layout.addLayout(body, 1)

        self.total_label = QLabel("")
        self.total_label.setObjectName("muted")
        layout.addWidget(self.total_label)

        if self.protocol == "dpuart":
            hint_text = (
                "勾选要上传的文件，点击“开始上传”后本机立即发起 DPUART，按列表顺序"
                "逐个发送勾选的文件；列表上传不弹出进度窗口，发送进度显示在右侧"
                "“快速发送”面板（切到 DPUART）每行的进度条里，可逐文件暂停/继续。"
                "只想保存列表和勾选（不发送）就点“确定”；"
                "点“取消”则本次改动全部作废。对端保持空闲即可自动接收，也可以先点"
                "“接收 DPUART…”；发送包大小在“工具 → 选项 → DPUART”设置。"
            )
        else:
            hint_text = (
                "勾选要上传的文件，点击“开始上传”后本机立即发起 ZMODEM，只发送勾选的文件。"
                "只想保存列表和勾选（不发送）就点“确定”；点“取消”则本次改动全部作废。"
                "两端都运行本软件时，对端会自动接收，不需要在对端输入 rz；"
                "若对端是 Linux shell，可在下方填写 rz -y。"
            )
        hint = QLabel(hint_text)
        hint.setWordWrap(True)
        hint.setObjectName("hint")
        layout.addWidget(hint)

        self.command_edit = QLineEdit(remote_command)
        self.command_edit.setPlaceholderText("可选，例如：rz -y  （对端是本软件时留空）")
        if self.protocol == "zmodem":
            form = QFormLayout()
            form.addRow("远端启动命令", self.command_edit)
            layout.addLayout(form)

        bottom = QHBoxLayout()
        bottom.addStretch(1)
        self.cancel_button = QPushButton("取消")
        self.cancel_button.clicked.connect(self.reject)
        self.ok_button = QPushButton("确定")
        self.ok_button.setToolTip("保存当前的列表和勾选，不发送")
        self.ok_button.clicked.connect(self._save_only)
        self.start_button = QPushButton("开始上传")
        self.start_button.setObjectName("primary")
        self.start_button.setToolTip("保存并立即发送勾选的文件")
        self.start_button.clicked.connect(self._start)
        # 回车默认“确定”，避免误触发送；取消/开始上传只响应点击
        for btn in (self.cancel_button, self.start_button):
            btn.setAutoDefault(False)
        self.ok_button.setDefault(True)
        bottom.addWidget(self.cancel_button)
        bottom.addWidget(self.ok_button)
        bottom.addWidget(self.start_button)
        layout.addLayout(bottom)

        for path in path_list:
            self._append(path)
        self.list_widget.itemChanged.connect(self._on_item_changed)
        self.list_widget.itemDoubleClicked.connect(self._on_item_double_clicked)
        self.list_widget.currentItemChanged.connect(self._update_alias_button)
        self._update_total()

    def _display_text(self, path: str) -> str:
        try:
            size = os.path.getsize(path)
        except OSError:
            size = 0
        name = os.path.basename(path)
        alias = self._aliases.get(_file_key(path))
        if alias:
            name = f"{alias}（{name}）"
        return f"{name}    ({human_size(size)})"

    def _tooltip_text(self, path: str) -> str:
        alias = self._aliases.get(_file_key(path))
        return f"别名：{alias}\n{path}" if alias else path

    def _append(self, path: str) -> None:
        if not os.path.isfile(path):
            return
        if path in self.paths:
            return
        self.paths.append(path)
        item = QListWidgetItem(self._display_text(path))
        item.setData(Qt.ItemDataRole.UserRole, path)
        item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
        state = (Qt.CheckState.Unchecked if _file_key(path) in self._unchecked_keys
                 else Qt.CheckState.Checked)
        item.setCheckState(state)
        item.setToolTip(self._tooltip_text(path))
        self.list_widget.addItem(item)

    def checked_paths(self) -> list[str]:
        """按列表顺序返回被勾选的文件。"""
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
        """按列表顺序返回未勾选的文件，用于下次打开时还原。"""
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
    # 别名
    # ------------------------------------------------------------------
    def aliases(self) -> dict[str, str]:
        """当前列表的别名：file_key -> 别名。"""
        keys = {_file_key(path) for path in self.paths}
        return {
            key: alias for key, alias in self._aliases.items()
            if key in keys
        }

    def _update_alias_button(self, *_args) -> None:
        self.alias_button.setEnabled(self.list_widget.currentItem() is not None)

    def _edit_selected_alias(self) -> None:
        self._edit_alias_for_item(self.list_widget.currentItem())

    def _on_item_double_clicked(self, item: QListWidgetItem) -> None:
        self._edit_alias_for_item(item)

    def _edit_alias_for_item(self, item: Optional[QListWidgetItem]) -> None:
        if item is None:
            return
        path = item.data(Qt.ItemDataRole.UserRole)
        if not path:
            return
        path = str(path)
        key = _file_key(path)
        current = self._aliases.get(key, "")
        alias = prompt_alias(
            self, path, current, self.paths, self._aliases
        )
        if alias is None or alias == current:
            return
        if alias:
            self._aliases[key] = alias
        else:
            self._aliases.pop(key, None)
        item.setText(self._display_text(path))
        item.setToolTip(self._tooltip_text(path))

    def _on_item_changed(self, *_args) -> None:
        self._sync_unchecked()
        self._update_total()

    def _sync_unchecked(self) -> None:
        """记住当前未勾选的文件，同一窗口内移除后再加入也能还原。"""
        self._unchecked_keys = {_file_key(p) for p in self.unchecked_paths()}

    def _add_files(self) -> None:
        files, _ = QFileDialog.getOpenFileNames(self, "选择要上传的文件", "", "所有文件 (*.*)")
        for path in files:
            self._append(path)
        self._update_total()

    def _remove_selected(self) -> None:
        row = self.list_widget.currentRow()
        if row < 0:
            return
        self._aliases.pop(_file_key(self.paths[row]), None)
        self.list_widget.takeItem(row)
        del self.paths[row]
        self._sync_unchecked()
        self._update_total()
        self._update_alias_button()

    def _clear(self) -> None:
        self.list_widget.clear()
        self.paths.clear()
        self._aliases.clear()
        self._sync_unchecked()
        self._update_total()
        self._update_alias_button()

    def _toggle_all(self) -> None:
        checked = self.checked_paths()
        state = (Qt.CheckState.Unchecked if checked and len(checked) == len(self.paths)
                 else Qt.CheckState.Checked)
        self.list_widget.blockSignals(True)
        for row in range(self.list_widget.count()):
            self.list_widget.item(row).setCheckState(state)
        self.list_widget.blockSignals(False)
        self._sync_unchecked()
        self._update_total()

    def _move(self, delta: int) -> None:
        row = self.list_widget.currentRow()
        target = row + delta
        if row < 0 or target < 0 or target >= len(self.paths):
            return
        self.paths[row], self.paths[target] = self.paths[target], self.paths[row]
        item = self.list_widget.takeItem(row)
        self.list_widget.insertItem(target, item)
        self.list_widget.setCurrentRow(target)

    def _update_total(self, *_args) -> None:
        checked = self.checked_paths()
        total_all = sum(os.path.getsize(p) for p in self.paths if os.path.isfile(p))
        total_checked = sum(os.path.getsize(p) for p in checked if os.path.isfile(p))
        if not self.paths:
            text = "列表为空，请添加要上传的文件"
        elif len(checked) == len(self.paths):
            text = f"共 {len(self.paths)} 个文件，合计 {human_size(total_all)}"
        else:
            text = (f"共 {len(self.paths)} 个文件，已勾选 {len(checked)} 个，"
                    f"合计 {human_size(total_checked)}")
        self.total_label.setText(text)
        self.start_button.setEnabled(bool(checked))
        all_checked = bool(checked) and len(checked) == len(self.paths)
        self.select_all_button.setText("全不选" if all_checked else "全选")

    def _save_only(self) -> None:
        """只保存列表与勾选，不发送；列表为空也允许（等于清空上传列表）。"""
        self.selected = self.checked_paths()
        self.start_transfer = False
        self.remote_command = self.command_edit.text().strip()
        self.accept()

    def _start(self) -> None:
        checked = self.checked_paths()
        if not self.paths:
            QMessageBox.warning(self, f"{self.display_name} 上传", "请先添加要上传的文件。")
            return
        if not checked:
            QMessageBox.warning(self, f"{self.display_name} 上传", "请至少勾选一个要上传的文件。")
            return
        missing = [p for p in checked if not os.path.isfile(p)]
        if missing:
            QMessageBox.warning(
                self, f"{self.display_name} 上传",
                "以下文件不存在：\n" + "\n".join(missing),
            )
            return
        self.selected = checked
        self.start_transfer = True
        self.remote_command = self.command_edit.text().strip()
        self.accept()

    def dragEnterEvent(self, event) -> None:
        if event.mimeData().hasUrls():
            event.acceptProposedAction()

    def dropEvent(self, event) -> None:
        for url in event.mimeData().urls():
            if url.isLocalFile():
                self._append(url.toLocalFile())
        self._update_total()
        event.acceptProposedAction()


class DpuartUploadDialog(ZmodemUploadDialog):
    """DPUART 上传列表（与 ZMODEM 列表共用实现，但不显示远端命令）。"""

    def __init__(self, paths: list[str], parent=None,
                 unchecked: Optional[Iterable[str]] = None,
                 aliases: Optional[dict[str, str]] = None) -> None:
        super().__init__(
            paths, "", parent, unchecked=unchecked, protocol="dpuart",
            aliases=aliases,
        )


class AsciiSendDialog(QDialog):
    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("发送 ASCII 文本")
        self.setMinimumWidth(520)
        self.path = ""
        layout = QVBoxLayout(self)
        form = QFormLayout()

        row = QHBoxLayout()
        self.path_edit = QLineEdit()
        self.path_edit.setPlaceholderText("选择文本文件…")
        browse = QPushButton("浏览…")
        browse.clicked.connect(self._browse)
        row.addWidget(self.path_edit, 1)
        row.addWidget(browse)
        form.addRow("文件", row)

        self.newline_combo = QComboBox()
        self.newline_combo.addItem("转换为 CRLF（Windows）", "crlf")
        self.newline_combo.addItem("转换为 LF（Unix）", "lf")
        self.newline_combo.addItem("不转换", "none")
        form.addRow("换行符", self.newline_combo)

        self.line_delay = QSpinBox()
        self.line_delay.setRange(0, 5000)
        self.line_delay.setSuffix(" ms")
        self.line_delay.setValue(0)
        form.addRow("每行延迟", self.line_delay)

        self.char_delay = QSpinBox()
        self.char_delay.setRange(0, 200)
        self.char_delay.setSuffix(" ms")
        self.char_delay.setValue(0)
        form.addRow("每字符延迟", self.char_delay)
        layout.addLayout(form)

        hint = QLabel("发送文本时可加入延迟，避免对端处理不过来。")
        hint.setObjectName("hint")
        layout.addWidget(hint)

        buttons = QHBoxLayout()
        buttons.addStretch(1)
        cancel = QPushButton("取消")
        cancel.clicked.connect(self.reject)
        start = QPushButton("开始发送")
        start.setObjectName("primary")
        start.clicked.connect(self._start)
        buttons.addWidget(cancel)
        buttons.addWidget(start)
        layout.addLayout(buttons)

    def _browse(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, "选择文本文件", "", "文本文件 (*.txt *.log *.ini *.cfg *.sh *.py);;所有文件 (*.*)"
        )
        if path:
            self.path_edit.setText(path)

    def _start(self) -> None:
        path = self.path_edit.text().strip()
        if not path or not os.path.isfile(path):
            QMessageBox.warning(self, "发送 ASCII", "请选择有效的文件。")
            return
        self.path = path
        self.accept()

    def values(self) -> tuple[str, str, float, float]:
        return (
            self.path,
            self.newline_combo.currentData(),
            self.line_delay.value() / 1000.0,
            self.char_delay.value() / 1000.0,
        )


class TftpDialog(QDialog):
    log_message = pyqtSignal(str)

    def __init__(self, root: str, port: int, allow_write: bool, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("TFTP 服务器")
        self.setMinimumSize(640, 480)
        self.setWindowFlag(Qt.WindowType.WindowContextHelpButtonHint, False)
        self.server: Optional[TFTPServer] = None
        self.log_message.connect(self._append_log)

        layout = QVBoxLayout(self)
        form = QFormLayout()
        row = QHBoxLayout()
        self.root_edit = QLineEdit(root)
        browse = QPushButton("浏览…")
        browse.clicked.connect(self._browse)
        row.addWidget(self.root_edit, 1)
        row.addWidget(browse)
        form.addRow("根目录", row)

        self.port_spin = QSpinBox()
        self.port_spin.setRange(1, 65535)
        self.port_spin.setValue(int(port))
        form.addRow("UDP 端口", self.port_spin)

        self.write_check = QCheckBox("允许设备上传（写入根目录）")
        self.write_check.setChecked(allow_write)
        form.addRow("", self.write_check)
        layout.addLayout(form)

        self.status_label = QLabel("未启动")
        self.status_label.setObjectName("statusStrong")
        layout.addWidget(self.status_label)

        self.log_view = QPlainTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setMaximumBlockCount(1000)
        layout.addWidget(self.log_view, 1)

        hint = QLabel("提示：设备与 Windows 服务器需网络互通，并在防火墙中放行所选 UDP 端口。")
        hint.setObjectName("hint")
        hint.setWordWrap(True)
        layout.addWidget(hint)

        bottom = QHBoxLayout()
        bottom.addStretch(1)
        self.toggle_button = QPushButton("启动服务器")
        self.toggle_button.setObjectName("primary")
        self.toggle_button.clicked.connect(self._toggle)
        close_button = QPushButton("关闭")
        close_button.clicked.connect(self.accept)
        bottom.addWidget(self.toggle_button)
        bottom.addWidget(close_button)
        layout.addLayout(bottom)

    def _browse(self) -> None:
        path = QFileDialog.getExistingDirectory(self, "选择 TFTP 根目录", self.root_edit.text())
        if path:
            self.root_edit.setText(path)

    def _toggle(self) -> None:
        if self.server is not None:
            self.server.stop()
            self.server = None
            self.toggle_button.setText("启动服务器")
            self.status_label.setText("已停止")
            self.status_label.setStyleSheet("color: #6B7280;")
            return
        root = self.root_edit.text().strip()
        if not root:
            QMessageBox.warning(self, "TFTP", "请选择根目录。")
            return
        try:
            os.makedirs(root, exist_ok=True)
        except OSError as exc:
            QMessageBox.critical(self, "TFTP", f"无法创建根目录：{exc}")
            return
        self.server = TFTPServer(
            root=root,
            port=self.port_spin.value(),
            allow_write=self.write_check.isChecked(),
            log=self.log_message.emit,
        )
        try:
            self.server.start()
        except OSError as exc:
            self.server = None
            QMessageBox.critical(self, "TFTP", f"启动失败：{exc}\n\n端口可能已被占用，请换一个端口。")
            return
        self.toggle_button.setText("停止服务器")
        self.status_label.setText(
            f"运行中：UDP {self.server.port}，根目录 {self.server.root}"
        )
        self.status_label.setStyleSheet("color: #047857;")

    def _append_log(self, message: str) -> None:
        self.log_view.appendPlainText(f"{time.strftime('%H:%M:%S')}  {message}")

    def closeEvent(self, event) -> None:
        if self.server is not None:
            self.server.stop()
            self.server = None
        event.accept()


#: 拖放传输可选的协议：(键, 显示名, 说明)
PROTOCOL_CHOICES: tuple[tuple[str, str, str], ...] = (
    ("zmodem", "ZMODEM 上传（推荐）",
     "速度快、支持多文件；对端是本软件时自动接收，对端是 Linux shell 时自动发送远端命令。"),
    ("dpuart", "DPUART 上传",
     "自定义协议；多文件独立会话，暂停一个文件时其他文件可继续；带 CRC32/SHA-256 校验，全部暂停后可断开串口再继续。"),
    ("ymodem", "YMODEM 上传",
     "支持多文件并携带文件名；需要对方先点“接收 Ymodem”。"),
    ("xmodem", "XMODEM 上传",
     "单文件、兼容性最好；需要对方先点“接收 Xmodem”。"),
    ("kermit", "Kermit 上传",
     "实验性协议、速度较慢；需要对方先点“接收 Kermit”。"),
    ("binary", "二进制直发",
     "不做协议封装，直接写串口；适合对方自己保存原始字节流。"),
    ("ascii", "文本发送",
     "按文本编码发送、不转换换行；适合日志、脚本、配置。"),
)

#: 只支持单个文件的协议
SINGLE_FILE_PROTOCOLS = ("xmodem", "ascii", "binary")


class ProtocolChooseDialog(QDialog):
    """把文件拖进窗口后，选择用哪种协议发送。"""

    def __init__(self, paths: list[str], protocol: str = "zmodem",
                 remote_command: str = "", parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("拖放传输：选择协议")
        self.setMinimumSize(600, 470)
        self.setWindowFlag(Qt.WindowType.WindowContextHelpButtonHint, False)
        self.paths = [p for p in paths if os.path.isfile(p)]
        self.protocol = protocol
        self.remote_command = remote_command

        total = sum(os.path.getsize(p) for p in self.paths)
        multi = len(self.paths) > 1

        layout = QVBoxLayout(self)
        title = QLabel(f"准备发送 {len(self.paths)} 个文件，合计 {human_size(total)}")
        title.setObjectName("statusStrong")
        layout.addWidget(title)

        self.file_list = QListWidget()
        self.file_list.setSelectionMode(QListWidget.SelectionMode.NoSelection)
        for path in self.paths:
            item = QListWidgetItem(
                f"{os.path.basename(path)}    ({human_size(os.path.getsize(path))})"
            )
            item.setToolTip(path)
            self.file_list.addItem(item)
        self.file_list.setMaximumHeight(170)
        layout.addWidget(self.file_list)

        form = QFormLayout()
        self.protocol_combo = QComboBox()
        for key, label, desc in PROTOCOL_CHOICES:
            self.protocol_combo.addItem(label, key)
            self.protocol_combo.setItemData(
                self.protocol_combo.count() - 1, desc, Qt.ItemDataRole.ToolTipRole
            )
        index = self.protocol_combo.findData(protocol)
        if index < 0:
            index = 0
        self.protocol_combo.setCurrentIndex(index)
        form.addRow("传输协议", self.protocol_combo)

        self.command_label = QLabel("远端命令")
        self.command_edit = QLineEdit(remote_command)
        self.command_edit.setPlaceholderText("可选，例如：rz -y（对端是本软件时留空）")
        form.addRow(self.command_label, self.command_edit)
        layout.addLayout(form)

        self.description = QLabel("")
        self.description.setWordWrap(True)
        self.description.setObjectName("hint")
        layout.addWidget(self.description)

        self.note = QLabel(
            "选好协议点“开始传输”，点“取消”不会发送任何数据。"
            "接收端需要先进入对应协议的等待状态（ZMODEM 会自动等待）。"
        )
        self.note.setWordWrap(True)
        self.note.setObjectName("hint")
        layout.addWidget(self.note)

        bottom = QHBoxLayout()
        bottom.addStretch(1)
        cancel = QPushButton("取消")
        cancel.clicked.connect(self.reject)
        self.start_button = QPushButton("开始传输")
        self.start_button.setObjectName("primary")
        self.start_button.clicked.connect(self._start)
        bottom.addWidget(cancel)
        bottom.addWidget(self.start_button)
        layout.addLayout(bottom)

        if multi:
            for key in SINGLE_FILE_PROTOCOLS:
                row = self.protocol_combo.findData(key)
                item = self.protocol_combo.model().item(row) if row >= 0 else None
                if item is not None:
                    item.setEnabled(False)
            if self.protocol_combo.currentData() in SINGLE_FILE_PROTOCOLS:
                self.protocol_combo.setCurrentIndex(0)

        self.protocol_combo.currentIndexChanged.connect(self._on_protocol_changed)
        self._on_protocol_changed()

    def _on_protocol_changed(self, _index: int = 0) -> None:
        key = self.protocol_combo.currentData()
        index = self.protocol_combo.currentIndex()
        desc = ""
        if 0 <= index < len(PROTOCOL_CHOICES):
            desc = PROTOCOL_CHOICES[index][2]
        self.description.setText(desc)
        is_zmodem = key == "zmodem"
        self.command_label.setEnabled(is_zmodem)
        self.command_edit.setEnabled(is_zmodem)
        if not is_zmodem:
            self.command_edit.setToolTip("只有 ZMODEM 会用到远端命令")
        else:
            self.command_edit.setToolTip("")

    def _start(self) -> None:
        if not self.paths:
            QMessageBox.warning(self, "拖放传输", "没有可发送的文件。")
            return
        self.protocol = self.protocol_combo.currentData()
        self.remote_command = self.command_edit.text().strip()
        self.accept()


class OptionsDialog(QDialog):
    def __init__(self, options: dict, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("选项")
        self.setMinimumSize(560, 430)
        self.setWindowFlag(Qt.WindowType.WindowContextHelpButtonHint, False)
        self._options = dict(options)

        layout = QVBoxLayout(self)
        tabs = QTabWidget()
        layout.addWidget(tabs, 1)

        # 终端
        terminal_tab = QWidget()
        tform = QFormLayout(terminal_tab)
        self.encoding_combo = QComboBox()
        for label, value in (("UTF-8", "utf-8"), ("GBK", "gbk"), ("GB18030", "gb18030"),
                             ("Latin-1", "latin-1")):
            self.encoding_combo.addItem(label, value)
        index = self.encoding_combo.findData(options.get("encoding", "utf-8"))
        self.encoding_combo.setCurrentIndex(max(0, index))
        tform.addRow("终端编码", self.encoding_combo)

        self.font_size = QDoubleSpinBox()
        self.font_size.setRange(8.0, 22.0)
        self.font_size.setSingleStep(0.5)
        self.font_size.setValue(float(options.get("font_size", 10.5)))
        tform.addRow("终端字号", self.font_size)

        self.local_echo = QCheckBox("本地回显（输入字符立即显示）")
        self.local_echo.setChecked(bool(options.get("local_echo", False)))
        tform.addRow("", self.local_echo)

        self.strip_ansi = QCheckBox("过滤 ANSI 颜色/控制序列")
        self.strip_ansi.setChecked(bool(options.get("strip_ansi", True)))
        tform.addRow("", self.strip_ansi)
        tabs.addTab(terminal_tab, "终端")

        # 接收（对所有接收协议生效）
        rtab = QWidget()
        rform = QFormLayout(rtab)
        row = QHBoxLayout()
        self.download_dir = QLineEdit(options.get("download_dir", ""))
        browse = QPushButton("浏览…")
        browse.clicked.connect(self._browse_download)
        row.addWidget(self.download_dir, 1)
        row.addWidget(browse)
        rform.addRow("默认接收目录", row)

        self.overwrite = QCheckBox("同名文件直接覆盖（默认自动改名）")
        self.overwrite.setChecked(bool(options.get("overwrite", False)))
        rform.addRow("", self.overwrite)

        self.auto_receive = QCheckBox(
            "自动接收 ZMODEM / DPUART（对端发起时自动开始，无需敲 rz）"
        )
        self.auto_receive.setChecked(bool(options.get("auto_receive", True)))
        rform.addRow("", self.auto_receive)

        rhint = QLabel(
            "ZMODEM / DPUART / YMODEM / XMODEM / Kermit / ASCII / TFTP 接收都默认保存到这个目录；"
            "接收时还可以在进度窗口点“更改…”临时换目录。"
        )
        rhint.setWordWrap(True)
        rhint.setObjectName("hint")
        rform.addRow("", rhint)
        tabs.addTab(rtab, "接收")

        # ZMODEM
        ztab = QWidget()
        zform = QFormLayout(ztab)
        self.handshake_timeout = QSpinBox()
        self.handshake_timeout.setRange(5, 180)
        self.handshake_timeout.setSuffix(" 秒")
        self.handshake_timeout.setValue(int(options.get("handshake_timeout", 20)))
        zform.addRow("ZMODEM 握手超时", self.handshake_timeout)

        self.frame_size = QComboBox()
        for value in (256, 512, 1024, 2048, 4096):
            self.frame_size.addItem(str(value), value)
        index = self.frame_size.findData(int(options.get("frame_size", 4096)))
        self.frame_size.setCurrentIndex(max(0, index))
        zform.addRow("ZMODEM 帧大小", self.frame_size)

        self.remote_command = QLineEdit(options.get("remote_command", ""))
        self.remote_command.setPlaceholderText("可选，例如 rz -y；对端是本软件时留空")
        zform.addRow("默认远端命令", self.remote_command)
        tabs.addTab(ztab, "ZMODEM")

        # DPUART
        dtab = QWidget()
        dform = QFormLayout(dtab)
        self.dpuart_packet_size = QComboBox()
        for value in (128, 256, 512, 1024, 2048, 4096, 8192, 16384):
            self.dpuart_packet_size.addItem(f"{value} 字节", value)
        index = self.dpuart_packet_size.findData(
            int(options.get("dpuart_packet_size", 4096))
        )
        self.dpuart_packet_size.setCurrentIndex(max(0, index))
        dform.addRow("发送包大小", self.dpuart_packet_size)

        self.dpuart_hint = QLabel(
            "DPUART 每个数据包带 CRC32，整个文件再校验 SHA-256；校验出错会 NAK 并自动重发。\n"
            "每个文件默认作为独立会话排队；快速发送列表里可以暂停一个文件，"
            "同时继续发送其他文件，每行还会显示独立进度条。\n"
            "列表上传不弹出进度窗口，整批“全部暂停/全部继续/停止”在列表底栏；"
            "直接发送时在进度窗口控制。全部暂停确认后可断开串口，重新连接再继续。"
            "包大小只在发送端生效，接收端自动适应。"
        )
        self.dpuart_hint.setWordWrap(True)
        self.dpuart_hint.setObjectName("hint")
        dform.addRow("", self.dpuart_hint)
        tabs.addTab(dtab, "DPUART")

        # 说明
        hint = QLabel(
            "自动接收原理：接收端在终端空闲时检测 ZMODEM 的 ZRQINIT 帧，"
            "以及 DPUART 的 START 帧；检测到后自动进入对应接收状态。"
            "发送端发起 ZMODEM/DPUART 上传即可，双方都不需要输入命令行。"
            "把文件直接拖到窗口里，可以先选协议再发送。"
        )
        hint.setWordWrap(True)
        hint.setObjectName("hint")
        layout.addWidget(hint)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok |
                                   QDialogButtonBox.StandardButton.Cancel)
        buttons.button(QDialogButtonBox.StandardButton.Ok).setText("确定")
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _browse_download(self) -> None:
        path = QFileDialog.getExistingDirectory(self, "选择接收目录", self.download_dir.text())
        if path:
            self.download_dir.setText(path)

    def values(self) -> dict:
        result = dict(self._options)
        result.update({
            "encoding": self.encoding_combo.currentData(),
            "font_size": self.font_size.value(),
            "local_echo": self.local_echo.isChecked(),
            "strip_ansi": self.strip_ansi.isChecked(),
            "auto_receive": self.auto_receive.isChecked(),
            "download_dir": self.download_dir.text().strip(),
            "overwrite": self.overwrite.isChecked(),
            "handshake_timeout": self.handshake_timeout.value(),
            "frame_size": self.frame_size.currentData(),
            "dpuart_packet_size": self.dpuart_packet_size.currentData(),
            "remote_command": self.remote_command.text().strip(),
        })
        return result


class HelpDialog(QDialog):
    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("使用说明")
        self.resize(700, 560)
        layout = QVBoxLayout(self)
        browser = QTextBrowser()
        browser.setOpenExternalLinks(True)
        browser.setHtml(
            """
            <h2>串口传输终端</h2>
            <p>用于两台 Windows 机器通过 CH340 USB 串口（或任意串口）互传文件。</p>
            <h3>第一次使用</h3>
            <ol>
              <li>安装 CH340 驱动，设备管理器中确认出现 COM 端口。</li>
              <li>用杜邦线/串口线连接两端：TX↔RX、RX↔TX、GND↔GND（必要时接 3.3V/5V，注意电平）。</li>
              <li>两端打开本软件，选择对应 COM 口，设置相同波特率（默认 115200 8N1），点击“连接”。</li>
            </ol>
            <h3>ZMODEM 上传（无需命令行）</h3>
            <ol>
              <li>接收端：保持终端打开，确认“工具 → 选项 → 接收”里的“自动接收 ZMODEM / DPUART”已勾选。</li>
              <li>发送端：把文件加入“ZMODEM 上传列表”，勾选要发送的项，点击“开始上传”；
                  只想保存列表和勾选就点“确定”。列表顺序、移出与勾选都会保存，下次打开与上次一致。</li>
              <li>接收端会自动检测并弹出接收进度，文件保存到设置的接收目录。</li>
            </ol>
            <p>如果对端是 Linux shell：在“ZMODEM 上传列表”的“远端启动命令”中填 <code>rz -y</code>，
            程序会先自动发送该命令再开始。</p>
            <h3>DPUART（可暂停、断线续传）</h3>
            <p>发送端点“传输 → 发送 DPUART…”或打开“DPUART 上传列表…”。接收端保持终端空闲并开启
            自动接收即可自动检测 DPUART 请求，也可以手动点“传输 → 接收 DPUART…”。DPUART 是本软件的
            自定义协议：每个数据包带 CRC32，整文件再校验 SHA-256，校验失败会自动重发。发送包大小在
            “工具 → 选项 → DPUART”设置，可选 128 字节到 16 KB。发送列表里的每个文件默认
            作为一个独立会话排队，接收端只需启动一次接收；旧版单会话批量仍然兼容。</p>
            <p>逐文件暂停：在右侧“快速发送”列表切到 DPUART，每行都有“发送”和“暂停/继续”
            按钮，并在文件名下方显示该文件的独立进度条。暂停一个文件后，其他文件仍会继续发送；
            被暂停的文件点“继续”后重新排队，轮到它时从断点恢复。这需要两端都更新到支持多会话的版本。</p>
            <p>列表上传：进度直接显示在快速发送列表的行内，不再弹出进度窗口；列表底部的
            “全部暂停/全部继续”和“停止”控制整批。批次结束后保留最后状态，点行内“发送”可重发。</p>
            <p>全部暂停：在发送端快速发送列表底栏或进度窗口点“全部暂停”，等接收方确认后状态会提示
            可以断开串口；这时关闭串口或拔掉 USB 线都不会中断传输。重新连接串口后点“全部继续”，
            程序会发送继续帧，接收方回确认帧，然后从已确认的位置接着传。接收端不需要点“继续”。
            两端程序都必须保持打开；暂停握手尚未完成时断开仍会取消传输。</p>
            <h3>快速发送面板</h3>
            <p>窗口右侧的“快速发送”是常驻的上传列表：顶部可切换 ZMODEM / DPUART，两种协议各自保存
            一份列表与勾选状态；添加或拖入文件、勾选后点“开始上传”即可，不需要每次走“传输”菜单。
            面板和对应协议的“上传列表…”对话框共用同一份数据，改动会立即保存。ZMODEM 的“更多…”
            可设置远端启动命令，DPUART 的“更多…”管理自己的上传列表。DPUART 模式下每行还有
            单独的“发送”和“暂停/继续”按钮，可以只发某个文件或暂停某个文件后继续发其他文件。
            在快速发送列表或“上传列表…”对话框中双击文件名，或选中文件后点“别名…”，可以给文件
            起别名，列表中显示为“别名（原文件名）”，用来区分不同目录下的同名文件。发送时别名
            会作为接收端保存的文件名；如需保留扩展名，请在别名中一起填写（例如“固件A.bin”）。
            别名随列表保存，重复或包含文件名非法字符时会被拒绝。
            DPUART 列表上传不弹进度窗口，每行文件名下方单独显示进度条，底部提供“全部暂停/全部继续”
            和“停止”。面板可用“窗口 → 显示快速发送面板”（Ctrl+Shift+L）显示或隐藏，右上角 × 也能关掉。</p>
            <h3>暂停 / 继续</h3>
            <p>发送（上传）时进度窗口里有“暂停”按钮，点一下变成“继续”；DPUART 多文件发送时
            显示为“全部暂停/全部继续”，快速发送列表里还可以逐文件暂停/继续；列表上传时这些
            整批按钮在快速发送列表底部。暂停会在当前
            数据块/数据段传完后生效，继续后从当前位置接着传，不会从头重来；暂停时间
            不计入“用时”和平均速率。为了让对端在暂停期间不超时，程序会自动应答对方的
            重发请求并保活（ZMODEM 每几秒仅放行 1 个字节），所以暂停时进度条基本不动
            但可能缓慢前进。接收方向由对端决定何时发送，暂不支持暂停。</p>
            <h3>XMODEM / YMODEM</h3>
            <p>接收端先点“接收 Xmodem/Ymodem”，发送端再点“发送 Xmodem/Ymodem”。
            XMODEM 不携带文件名；YMODEM 支持多文件与文件名。</p>
            <h3>拖放添加文件</h3>
            <p>把文件拖到窗口里，会直接添加到右侧“快速发送”面板当前协议的列表，不弹出协议选择框，
            也不会自动开始发送；面板隐藏时会自动打开。ZMODEM 与 DPUART 列表各自保存，文件已存在
            时不会重复添加，文件夹会被忽略。添加后勾选文件并点“开始上传”；DPUART 也可点某行的
            “发送”。其它协议仍从“传输”菜单选择。</p>
            <h3>接收目录</h3>
            <p>所有接收协议都保存到“工具 → 选项 → 接收 → 默认接收目录”，
            不必每次选目录。接收中的进度窗口还有“更改…”按钮，可以临时换目录，
            之后到达的文件就写到新目录。</p>
            <h3>TFTP</h3>
            <p>“工具 → TFTP 服务器”，选择根目录和 UDP 端口（默认 69）。设备通过
            <code>tftp -g -r 文件名 服务器IP</code> 下载，或 <code>tftp -p</code> 上传。</p>
            <h3>常见问题</h3>
            <ul>
              <li><b>打不开串口</b>：被 SecureCRT/串口助手占用；关闭其他程序后重试。</li>
              <li><b>中文乱码</b>：在“选项 → 终端编码”切换 UTF-8 / GBK。</li>
              <li><b>ZMODEM 超时</b>：确认两端波特率一致、对端已启用自动接收，或填写 rz -y。</li>
              <li><b>CH340 收发乱码</b>：检查 TX/RX 是否交叉、GND 是否共地、波特率是否一致。</li>
              <li><b>高波特率</b>：最高可输入 15000000，但 CH340 通常最高约 2 Mbps，
              15 Mbps 需要串口芯片和驱动明确支持。</li>
            </ul>
            """
        )
        layout.addWidget(browser, 1)
        close = QPushButton("关闭")
        close.clicked.connect(self.accept)
        row = QHBoxLayout()
        row.addStretch(1)
        row.addWidget(close)
        layout.addLayout(row)
