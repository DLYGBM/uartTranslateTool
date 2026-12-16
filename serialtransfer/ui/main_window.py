"""主窗口：串口会话、终端、Transfer 菜单和所有传输入口。"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Optional

import serial
from PyQt6.QtCore import QByteArray, QEvent, QSettings, QSize, Qt, QTimer
from PyQt6.QtGui import QAction, QIcon, QIntValidator, QKeySequence
from PyQt6.QtWidgets import (
    QApplication,
    QComboBox,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from .. import __app_name__, __version__
from ..core.common import (
    TransferResult,
    file_key,
    format_transfer_summary,
    human_size,
)
from ..core.protocols.ascii import AsciiSender, BinarySender, RawReceiver
from ..core.protocols.dpuart import find_dpuart_request
from ..core.protocols.dpuart_batch import (
    DpuartBatchReceiver,
    DpuartBatchSender,
)
from ..core.protocols.kermit import KermitReceiver, KermitSender
from ..core.protocols.xmodem import XmodemReceiver, XmodemSender
from ..core.protocols.ymodem import YmodemReceiver, YmodemSender
from ..core.protocols.zmodem import (
    ZFILE,
    ZRQINIT,
    ZmodemReceiver,
    ZmodemSender,
    find_zmodem_request,
)
from ..core.serial_transport import (
    MAX_BAUDRATE,
    MIN_BAUDRATE,
    STANDARD_BAUDRATES,
    SerialConfig,
    SerialTransport,
    available_ports,
    validate_baudrate,
)
from .dialogs import (
    AsciiSendDialog,
    DpuartUploadDialog,
    HelpDialog,
    OptionsDialog,
    SerialSettingsDialog,
    TftpDialog,
    TransferDialog,
    ZmodemUploadDialog,
)
from .quick_send import QuickSendDock
from .terminal import TerminalView
from .workers import TransferWorker

BASE_DIR = Path(__file__).resolve().parents[2]
ICON_PATH = BASE_DIR / "assets" / "icon.png"


def _default_download_dir() -> str:
    return str(Path.home() / "Downloads" / "SerialTransfer")


class MainWindow(QMainWindow):
    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle(f"{__app_name__}  {__version__}")
        if ICON_PATH.exists():
            self.setWindowIcon(QIcon(str(ICON_PATH)))
        self.resize(1120, 740)
        self.setMinimumSize(860, 560)
        self.setAcceptDrops(True)

        self.settings = self._create_settings()
        self.options = self._load_options()
        self.serial_config = self._load_serial_config()
        self.upload_paths: list[str] = self._load_upload_list("zmodem")
        self.unchecked_paths: list[str] = self._load_unchecked("zmodem")
        self.upload_aliases: dict[str, str] = self._load_aliases("zmodem")
        self.dpuart_upload_paths: list[str] = self._load_upload_list("dpuart")
        self.dpuart_unchecked_paths: list[str] = self._load_unchecked("dpuart")
        self.dpuart_aliases: dict[str, str] = self._load_aliases("dpuart")
        self.quick_protocol = "zmodem"
        saved_protocol = str(self.settings.value("window/quick_protocol", "zmodem") or "zmodem")
        if saved_protocol in ("zmodem", "dpuart"):
            self.quick_protocol = saved_protocol
        self.transport = SerialTransport()
        self.worker: Optional[TransferWorker] = None
        self.transfer_dialog: Optional[TransferDialog] = None
        self.tftp_dialog: Optional[TftpDialog] = None
        self._busy = False
        self._sniff_tail = b""
        self._session_count = 0
        self._error_shown = False
        #: DPUART 批次结束后保留最后一次逐文件状态，用作列表里的完成进度
        self._dpuart_last_states: dict[str, dict] = {}

        self._build_ui()
        self._build_actions()
        self._build_menus()
        self._restore_window()
        self._apply_options()
        self._update_actions()
        self._update_status()

        self.poll_timer = QTimer(self)
        self.poll_timer.setInterval(30)
        self.poll_timer.timeout.connect(self._poll_serial)
        self.poll_timer.start()
        self.stats_timer = QTimer(self)
        self.stats_timer.setInterval(500)
        self.stats_timer.timeout.connect(self._update_stats)
        self.stats_timer.start()
        self.dpuart_jobs_timer = QTimer(self)
        self.dpuart_jobs_timer.setInterval(100)
        self.dpuart_jobs_timer.timeout.connect(self._refresh_dpuart_jobs)
        self.dpuart_jobs_timer.start()

    # ------------------------------------------------------------------
    # 配置
    # ------------------------------------------------------------------
    @staticmethod
    def _create_settings() -> QSettings:
        override = os.environ.get("SERIALTRANSFER_CONFIG")
        if override:
            return QSettings(override, QSettings.Format.IniFormat)
        return QSettings(QSettings.Format.IniFormat, QSettings.Scope.UserScope,
                         "SerialTransfer", "SerialTransfer")

    def _load_options(self) -> dict:
        defaults = {
            "encoding": "utf-8",
            "font_size": 10.5,
            "local_echo": False,
            "strip_ansi": True,
            "auto_receive": True,
            "download_dir": _default_download_dir(),
            "overwrite": False,
            "handshake_timeout": 20,
            "frame_size": 4096,
            "dpuart_packet_size": 4096,
            "remote_command": "",
        }
        result = {}
        for key, default in defaults.items():
            if isinstance(default, bool):
                result[key] = self.settings.value(f"options/{key}", default, type=bool)
            elif isinstance(default, int):
                result[key] = int(self.settings.value(f"options/{key}", default, type=int))
            elif isinstance(default, float):
                result[key] = float(self.settings.value(f"options/{key}", default, type=float))
            else:
                result[key] = str(self.settings.value(f"options/{key}", default))
        if not result["download_dir"]:
            result["download_dir"] = _default_download_dir()
        return result

    def _load_serial_config(self) -> SerialConfig:
        return SerialConfig(
            port=str(self.settings.value("serial/port", "")),
            baudrate=int(self.settings.value("serial/baudrate", 115200, type=int)),
            bytesize=int(self.settings.value("serial/bytesize", 8, type=int)),
            parity=str(self.settings.value("serial/parity", "N")),
            stopbits=float(self.settings.value("serial/stopbits", 1.0, type=float)),
            flow=str(self.settings.value("serial/flow", "none")),
            dtr=self.settings.value("serial/dtr", True, type=bool),
            rts=self.settings.value("serial/rts", True, type=bool),
        )

    def _load_upload_list(self, protocol: str = "zmodem") -> list[str]:
        value = self.settings.value(f"{protocol}/upload_list", [])
        if isinstance(value, str):
            value = [value] if value else []
        result = []
        for item in value or []:
            if item and os.path.isfile(item):
                result.append(str(item))
        return result

    def _load_unchecked(self, protocol: str = "zmodem") -> list[str]:
        """读取上次取消勾选的文件，下次打开上传列表时还原。"""
        value = self.settings.value(f"{protocol}/unchecked", [])
        if isinstance(value, str):
            value = [value] if value else []
        result = []
        for item in value or []:
            if not item:
                continue
            path = os.path.normpath(str(item))
            if os.path.isfile(path):
                result.append(path)
        return result

    def _remember_unchecked(self, paths: list[str], protocol: str = "zmodem") -> None:
        """上传列表每次勾选变化都记下来，点取消也不会丢。"""
        normalized = [os.path.normpath(p) for p in paths]
        if protocol == "dpuart":
            self.dpuart_unchecked_paths = normalized
        else:
            self.unchecked_paths = normalized

    def _load_aliases(self, protocol: str = "zmodem") -> dict[str, str]:
        """读取列表别名，返回 file_key -> 别名；文件已不存在的别名忽略。"""
        raw = self.settings.value(f"{protocol}/aliases", "")
        data: object = {}
        if isinstance(raw, dict):
            data = raw
        elif isinstance(raw, str) and raw.strip():
            try:
                data = json.loads(raw)
            except (TypeError, ValueError):
                data = {}
        result: dict[str, str] = {}
        if not isinstance(data, dict):
            return result
        for value_path, value_alias in data.items():
            if not isinstance(value_path, str) or not isinstance(value_alias, str):
                continue
            path = os.path.normpath(value_path)
            alias = value_alias.strip()
            if alias and os.path.isfile(path):
                result[file_key(path)] = alias
        return result

    def _alias_fields(self, protocol: str) -> dict[str, str]:
        if protocol == "dpuart":
            return self.dpuart_aliases
        return self.upload_aliases

    def _set_aliases(self, protocol: str, aliases: dict[str, str]) -> None:
        if protocol == "dpuart":
            self.dpuart_aliases = aliases
        else:
            self.upload_aliases = aliases

    def _upload_fields(self, protocol: str) -> tuple[list[str], list[str]]:
        if protocol == "dpuart":
            return self.dpuart_upload_paths, self.dpuart_unchecked_paths
        return self.upload_paths, self.unchecked_paths

    def _aliases_for_paths(
        self, protocol: str, paths: list[str]
    ) -> dict[str, str]:
        """只保留本次待发送文件的别名，避免把无关别名传给协议层。"""
        allowed = {file_key(path) for path in paths}
        return {
            key: alias
            for key, alias in self._alias_fields(protocol).items()
            if key in allowed
        }

    def _save_settings(self) -> None:
        cfg = self.serial_config
        self.settings.setValue("serial/port", cfg.port)
        self.settings.setValue("serial/baudrate", cfg.baudrate)
        self.settings.setValue("serial/bytesize", cfg.bytesize)
        self.settings.setValue("serial/parity", cfg.parity)
        self.settings.setValue("serial/stopbits", cfg.stopbits)
        self.settings.setValue("serial/flow", cfg.flow)
        self.settings.setValue("serial/dtr", cfg.dtr)
        self.settings.setValue("serial/rts", cfg.rts)
        for key, value in self.options.items():
            self.settings.setValue(f"options/{key}", value)
        for protocol in ("zmodem", "dpuart"):
            paths, unchecked = self._upload_fields(protocol)
            self.settings.setValue(f"{protocol}/upload_list", paths)
            self.settings.setValue(f"{protocol}/unchecked", unchecked)
            aliases = self._alias_fields(protocol)
            alias_data = {
                path: aliases[file_key(path)]
                for path in paths
                if file_key(path) in aliases
            }
            self.settings.setValue(
                f"{protocol}/aliases", json.dumps(alias_data, ensure_ascii=False)
            )
        self.settings.setValue("window/quick_protocol", self.quick_protocol)
        self.settings.setValue("window/quick_dock", self.quick_dock.isVisible())
        self.settings.setValue("window/geometry", self.saveGeometry())
        self.settings.sync()

    def _restore_window(self) -> None:
        geometry = self.settings.value("window/geometry", QByteArray())
        if isinstance(geometry, QByteArray) and not geometry.isEmpty():
            self.restoreGeometry(geometry)

    # ------------------------------------------------------------------
    # 界面
    # ------------------------------------------------------------------
    def _build_ui(self) -> None:
        central = QWidget()
        root = QVBoxLayout(central)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        bar = QWidget()
        self.connection_bar = bar
        bar.setObjectName("connectionBar")
        bar_layout = QHBoxLayout(bar)
        bar_layout.setContentsMargins(14, 8, 14, 8)
        bar_layout.setSpacing(8)
        self.app_title_label = QLabel(__app_name__)
        self.app_title_label.setObjectName("appTitle")
        bar_layout.addWidget(self.app_title_label)
        self.port_label = QLabel("串口")
        bar_layout.addWidget(self.port_label)
        self.port_combo = QComboBox()
        self.port_combo.setMinimumWidth(230)
        self.port_combo.setMaximumWidth(320)
        self.port_combo.setToolTip("选择 CH340 等串口设备")
        bar_layout.addWidget(self.port_combo)

        self.baud_label = QLabel("波特率")
        bar_layout.addWidget(self.baud_label)
        self.baud_combo = QComboBox()
        self.baud_combo.setEditable(True)
        self.baud_combo.setMinimumWidth(118)
        self.baud_combo.setValidator(QIntValidator(MIN_BAUDRATE, MAX_BAUDRATE, self))
        self.baud_combo.setToolTip(
            f"{MIN_BAUDRATE} ～ {MAX_BAUDRATE:,} bps，可直接输入；"
            "实际能否达到取决于串口芯片和驱动"
        )
        for baud in STANDARD_BAUDRATES:
            self.baud_combo.addItem(str(baud))
        bar_layout.addWidget(self.baud_combo)

        self.settings_button = QPushButton("设置…")
        self.settings_button.clicked.connect(self._open_serial_settings)
        bar_layout.addWidget(self.settings_button)

        self.connect_button = QPushButton("连接")
        self.connect_button.setObjectName("primary")
        self.connect_button.setMinimumWidth(86)
        self.connect_button.clicked.connect(self._toggle_connection)
        bar_layout.addWidget(self.connect_button)

        bar_layout.addStretch(1)
        self.state_dot = QLabel("●")
        self.state_dot.setStyleSheet("color: #9CA3AF; font-size: 14px;")
        bar_layout.addWidget(self.state_dot)
        self.state_label = QLabel("未连接")
        self.state_label.setObjectName("muted")
        bar_layout.addWidget(self.state_label)
        root.addWidget(bar)

        self._bar_updating = False
        bar.installEventFilter(self)

        terminal_host = QWidget()
        terminal_layout = QVBoxLayout(terminal_host)
        terminal_layout.setContentsMargins(12, 10, 12, 10)
        self.terminal = TerminalView()
        self.terminal.setAcceptDrops(False)
        self.terminal.viewport().setAcceptDrops(False)
        self.terminal.send.connect(self._send_terminal)
        self.terminal.local_echo = bool(self.options.get("local_echo", False))
        self.terminal.encoding = str(self.options.get("encoding", "utf-8"))
        self.terminal.strip_ansi_enabled = bool(self.options.get("strip_ansi", True))
        self.terminal.set_font_size(float(self.options.get("font_size", 10.5)))
        self.terminal.reset_decoder()
        terminal_layout.addWidget(self.terminal)
        root.addWidget(terminal_host, 1)
        self.setCentralWidget(central)

        # 右侧常驻的“快速发送”面板：不用每次点菜单去开上传列表
        self.quick_dock = QuickSendDock(self)
        self.quick_dock.set_protocol(self.quick_protocol)
        paths, unchecked = self._upload_fields(self.quick_protocol)
        self.quick_dock.set_files(
            paths, unchecked, self._alias_fields(self.quick_protocol)
        )
        self.quick_dock.send_requested.connect(self._quick_send)
        self.quick_dock.file_send_requested.connect(self._quick_send_file)
        self.quick_dock.file_pause_requested.connect(self._quick_pause_file)
        self.quick_dock.file_resume_requested.connect(self._quick_resume_file)
        self.quick_dock.pause_all_requested.connect(self._toggle_dpuart_pause_all)
        self.quick_dock.stop_requested.connect(self._stop_transfer)
        self.quick_dock.state_changed.connect(self._quick_state_changed)
        self.quick_dock.more_requested.connect(self._open_quick_upload_list)
        self.quick_dock.protocol_changed.connect(self._quick_protocol_changed)
        self.addDockWidget(Qt.DockWidgetArea.RightDockWidgetArea, self.quick_dock)
        visible = bool(self.settings.value("window/quick_dock", True, type=bool))
        self.quick_dock.setVisible(visible)

        self.status_port = QLabel("COM—")
        self.status_port.setObjectName("statusStrong")
        self.status_rx = QLabel("RX 0 B")
        self.status_tx = QLabel("TX 0 B")
        self.status_hint = QLabel("就绪")
        self.status_hint.setObjectName("muted")
        self.statusBar().addWidget(self.status_port)
        self.statusBar().addWidget(self.status_hint, 1)
        self.statusBar().addPermanentWidget(self.status_rx)
        self.statusBar().addPermanentWidget(self.status_tx)
        self.statusBar().setSizeGripEnabled(False)

        self._fill_ports()
        self._select_baud(self.serial_config.baudrate)
        self._show_welcome()
        self.baud_combo.currentTextChanged.connect(self._on_baud_changed)
        self.port_combo.currentIndexChanged.connect(self._on_port_changed)
        self._update_connection_bar_layout()

    def _update_connection_bar_layout(self) -> None:
        """顶部连接栏太窄时逐级隐藏次要内容，避免控件互相挤压重叠。

        窗口右侧的快速发送面板会占用宽度；窗口本身较窄时，工具栏更容易
        被压到小于所有控件的最小宽度。这里按优先级隐藏：标题 → 状态文字
        → “串口/波特率”标签 → 状态圆点 → 设置按钮 → 逐步收窄下拉框。
        窗口重新拉宽后会恢复。
        """
        bar = getattr(self, "connection_bar", None)
        if bar is None or getattr(self, "_bar_updating", False):
            return
        needed_attrs = (
            "app_title_label", "state_label", "port_label", "baud_label",
            "state_dot", "settings_button", "port_combo", "baud_combo",
        )
        if not all(hasattr(self, name) for name in needed_attrs):
            return
        available = bar.width()
        if available <= 0:
            return
        layout = bar.layout()
        self._bar_updating = True
        try:
            optional = (
                self.app_title_label, self.state_label, self.port_label,
                self.baud_label, self.state_dot, self.settings_button,
            )
            for widget in optional:
                widget.setVisible(True)
            self.port_combo.setMinimumWidth(230)
            self.baud_combo.setMinimumWidth(118)

            def required_width() -> int:
                if layout is not None:
                    layout.invalidate()
                return bar.minimumSizeHint().width()

            if required_width() > available:
                self.app_title_label.setVisible(False)
            if required_width() > available:
                self.state_label.setVisible(False)
            if required_width() > available:
                self.port_label.setVisible(False)
                self.baud_label.setVisible(False)
            if required_width() > available:
                self.state_dot.setVisible(False)
            if required_width() > available:
                self.settings_button.setVisible(False)
            if required_width() > available:
                self.port_combo.setMinimumWidth(160)
                self.baud_combo.setMinimumWidth(96)
            if required_width() > available:
                self.port_combo.setMinimumWidth(110)
                self.baud_combo.setMinimumWidth(80)
            if required_width() > available:
                self.port_combo.setMinimumWidth(64)
                self.baud_combo.setMinimumWidth(64)
        finally:
            self._bar_updating = False

    def eventFilter(self, obj, event) -> bool:  # noqa: N802 - Qt 接口
        if (obj is getattr(self, "connection_bar", None)
                and event.type() == QEvent.Type.Resize):
            self._update_connection_bar_layout()
        return super().eventFilter(obj, event)

    def _show_welcome(self) -> None:
        self.terminal.append_text(
            f"{__app_name__}  {__version__}\n"
            "────────────────────────────────────────────\n"
            "1. 选择串口与波特率，点击“连接”\n"
            "2. 传输 → 启动 Zmodem 上传（对端会自动接收，无需命令行）\n"
            "3. 支持 ZMODEM / DPUART / XMODEM / YMODEM / Kermit / ASCII / 二进制 / TFTP\n"
            "4. 把文件拖进窗口，可先选择协议再发送\n"
            "5. 右侧“快速发送”面板可切换 ZMODEM / DPUART，勾选文件即可直接上传\n"
            "6. 对端是 Linux shell 时，在 ZMODEM 上传列表里填写 rz -y\n\n"
        )

    def _fill_ports(self) -> None:
        current = self.port_combo.currentData() or self.serial_config.port
        self.port_combo.blockSignals(True)
        self.port_combo.clear()
        ports = available_ports()
        for device, desc in ports:
            self.port_combo.addItem(f"{device} · {desc}", device)
        if current and self.port_combo.findData(current) < 0:
            self.port_combo.addItem(f"{current} · 未检测到（当前保存）", current)
        if not ports and not current:
            self.port_combo.addItem("未检测到串口", "")
        index = self.port_combo.findData(current)
        if index >= 0:
            self.port_combo.setCurrentIndex(index)
        self.port_combo.blockSignals(False)

    def _select_baud(self, baud: int) -> None:
        self.baud_combo.blockSignals(True)
        text = str(baud)
        index = self.baud_combo.findText(text)
        if index >= 0:
            self.baud_combo.setCurrentIndex(index)
        else:
            self.baud_combo.setCurrentText(text)
        self.baud_combo.blockSignals(False)

    def _on_baud_changed(self, _text: str) -> None:
        self._sync_config_from_bar()

    def _on_port_changed(self, _index: int) -> None:
        self._sync_config_from_bar()

    def _sync_config_from_bar(self) -> None:
        if self.transport.is_open:
            return
        self.serial_config.port = self.port_combo.currentData() or ""
        try:
            self.serial_config.baudrate = int(self.baud_combo.currentText())
        except ValueError:
            pass

    # ------------------------------------------------------------------
    # 菜单和动作
    # ------------------------------------------------------------------
    def _make_action(self, text: str, slot, shortcut=None, enabled=False) -> QAction:
        action = QAction(text, self)
        action.triggered.connect(slot)
        action.setEnabled(enabled)
        if shortcut:
            action.setShortcut(QKeySequence(shortcut))
        return action

    def _build_actions(self) -> None:
        self.act_toggle = self._make_action("连接", self._toggle_connection, enabled=True)
        self.act_serial_settings = self._make_action("串口设置…", self._open_serial_settings, enabled=True)
        self.act_quit = self._make_action("退出", self.close)

        self.act_send_ascii = self._make_action("发送 ASCII…", self._send_ascii)
        self.act_recv_ascii = self._make_action("接收 ASCII…", self._recv_ascii)
        self.act_send_binary = self._make_action("发送二进制…", self._send_binary)
        self.act_send_kermit = self._make_action("发送 Kermit…", self._send_kermit)
        self.act_recv_kermit = self._make_action("接收 Kermit…", self._recv_kermit)
        self.act_send_xmodem = self._make_action("发送 Xmodem…", self._send_xmodem)
        self.act_recv_xmodem = self._make_action("接收 Xmodem…", self._recv_xmodem)
        self.act_send_ymodem = self._make_action("发送 Ymodem…", self._send_ymodem)
        self.act_recv_ymodem = self._make_action("接收 Ymodem…", self._recv_ymodem)
        self.act_send_dpuart = self._make_action("发送 DPUART…", self._send_dpuart)
        self.act_recv_dpuart = self._make_action("接收 DPUART…", self._recv_dpuart)
        self.act_dpuart_upload_list = self._make_action(
            "DPUART 上传列表…", self._open_dpuart_upload_list, enabled=True
        )
        self.act_start_dpuart_upload = self._make_action(
            "启动 DPUART 上传", self._start_dpuart_upload
        )
        self.act_start_dpuart_upload.setToolTip("发送 DPUART 上传列表里勾选的文件")
        self.act_recv_zmodem = self._make_action("接收 Zmodem（等待）…", self._recv_zmodem)
        self.act_upload_list = self._make_action("Zmodem 上传列表…", self._open_upload_list,
                                                 enabled=True)
        self.act_start_upload = self._make_action("启动 Zmodem 上传", self._start_zmodem_upload)
        self.act_start_upload.setToolTip(
            "上传列表里勾选的文件（未勾选的不发）；要改勾选请用“Zmodem 上传列表…”"
        )
        self.act_tftp = self._make_action("启动 TFTP 服务器…", self._open_tftp, enabled=True)

        self.act_script = self._make_action("发送脚本文件…", self._send_script)
        self.act_stop = self._make_action("停止当前传输", self._stop_transfer)
        self.act_send_kermit.setToolTip("Kermit 基础子集（实验性）；大文件建议使用 ZMODEM")
        self.act_recv_kermit.setToolTip("Kermit 基础子集（实验性）；大文件建议使用 ZMODEM")
        self.act_send_dpuart.setToolTip(
            "自定义 DPUART 协议：CRC32 校验、包大小可调；多文件独立会话，"
            "暂停一个文件时其他文件可继续，全部暂停后可断开串口再继续"
        )
        self.act_recv_dpuart.setToolTip("等待对端用 DPUART 发送文件（可连续接收多个）")
        self.act_options = self._make_action("选项…", self._open_options, enabled=True)
        self.act_clear = self._make_action("清屏", self._clear_terminal, enabled=True)
        self.act_top = self._make_action("窗口始终置顶", self._toggle_top, enabled=True)
        self.act_top.setCheckable(True)
        self.act_quick_send = self._make_action("显示快速发送面板", self._set_quick_dock_visible,
                                                shortcut="Ctrl+Shift+L", enabled=True)
        self.act_quick_send.setCheckable(True)
        self.act_quick_send.setChecked(self.quick_dock.isVisible())
        self.quick_dock.visibilityChanged.connect(self.act_quick_send.setChecked)
        self.act_help = self._make_action("使用说明", self._open_help, enabled=True)
        self.act_about = self._make_action("关于", self._about, enabled=True)

        self.transfer_actions = [
            self.act_send_ascii, self.act_recv_ascii, self.act_send_binary,
            self.act_send_kermit, self.act_recv_kermit,
            self.act_send_xmodem, self.act_recv_xmodem,
            self.act_send_ymodem, self.act_recv_ymodem,
            self.act_send_dpuart, self.act_recv_dpuart,
            self.act_start_dpuart_upload,
            self.act_recv_zmodem, self.act_start_upload,
        ]

    def _build_menus(self) -> None:
        file_menu = self.menuBar().addMenu("文件(&F)")
        file_menu.addAction(self.act_toggle)
        file_menu.addAction(self.act_serial_settings)
        file_menu.addSeparator()
        file_menu.addAction(self.act_quit)

        transfer_menu = self.menuBar().addMenu("传输(&T)")
        transfer_menu.addAction(self.act_send_ascii)
        transfer_menu.addAction(self.act_recv_ascii)
        transfer_menu.addSeparator()
        transfer_menu.addAction(self.act_send_binary)
        transfer_menu.addSeparator()
        transfer_menu.addAction(self.act_send_kermit)
        transfer_menu.addAction(self.act_recv_kermit)
        transfer_menu.addSeparator()
        transfer_menu.addAction(self.act_send_xmodem)
        transfer_menu.addAction(self.act_recv_xmodem)
        transfer_menu.addSeparator()
        transfer_menu.addAction(self.act_send_ymodem)
        transfer_menu.addAction(self.act_recv_ymodem)
        transfer_menu.addSeparator()
        transfer_menu.addAction(self.act_send_dpuart)
        transfer_menu.addAction(self.act_recv_dpuart)
        transfer_menu.addAction(self.act_dpuart_upload_list)
        transfer_menu.addAction(self.act_start_dpuart_upload)
        transfer_menu.addSeparator()
        transfer_menu.addAction(self.act_recv_zmodem)
        transfer_menu.addAction(self.act_upload_list)
        transfer_menu.addAction(self.act_start_upload)
        transfer_menu.addSeparator()
        transfer_menu.addAction(self.act_tftp)

        script_menu = self.menuBar().addMenu("脚本(&S)")
        script_menu.addAction(self.act_script)
        script_menu.addAction(self.act_stop)

        tools_menu = self.menuBar().addMenu("工具(&O)")
        tools_menu.addAction(self.act_serial_settings)
        tools_menu.addAction(self.act_options)
        tools_menu.addSeparator()
        tools_menu.addAction(self.act_tftp)
        tools_menu.addAction(self.act_upload_list)
        tools_menu.addAction(self.act_dpuart_upload_list)

        window_menu = self.menuBar().addMenu("窗口(&W)")
        window_menu.addAction(self.act_clear)
        window_menu.addAction(self.act_top)
        window_menu.addSeparator()
        window_menu.addAction(self.act_quick_send)

        help_menu = self.menuBar().addMenu("帮助(&H)")
        help_menu.addAction(self.act_help)
        help_menu.addAction(self.act_about)

    # ------------------------------------------------------------------
    # 串口连接
    # ------------------------------------------------------------------
    def _toggle_connection(self) -> None:
        if self.transport.is_open:
            self._disconnect()
        else:
            self._connect()

    def _connect(self) -> None:
        if self.transport.is_open:
            return
        port = self.port_combo.currentData()
        if not port:
            QMessageBox.warning(self, "连接串口", "没有可用的串口。\n请检查 CH340 驱动和设备管理器。")
            return
        try:
            baud = int(self.baud_combo.currentText())
        except ValueError:
            QMessageBox.warning(self, "连接串口", "波特率不是有效数字。")
            return
        try:
            baud = validate_baudrate(baud)
        except ValueError as exc:
            QMessageBox.warning(self, "连接串口", str(exc))
            return
        self.serial_config.port = port
        self.serial_config.baudrate = baud
        cfg = self.serial_config
        try:
            self.transport.open(cfg)
        except Exception as exc:  # noqa: BLE001
            text = str(exc)
            hint = ""
            if "拒绝访问" in text or "Access is denied" in text or "PermissionError" in text:
                hint = "\n\n串口可能被 SecureCRT、串口助手或其他程序占用。"
            if cfg.baudrate > 2_000_000:
                hint += (
                    "\n\n高波特率提示：CH340 通常最高约 2 Mbps；"
                    "15 Mbps 需要串口芯片和驱动支持。"
                )
            QMessageBox.critical(self, "连接失败", f"无法打开 {port}：{text}{hint}")
            return
        self._sniff_tail = b""
        self._error_shown = False
        self._apply_options()
        self.terminal.reset_decoder()
        self.terminal.append_message(f"已连接 {cfg.port}  {cfg.baudrate} {cfg.bytesize}{cfg.parity}{int(cfg.stopbits)}")
        if self.worker is not None and self.worker.isRunning():
            try:
                self.transport.begin_session()
            except Exception:
                pass
            if self._session_disconnect_safe() and self.transfer_dialog is not None:
                self.transfer_dialog.set_pause_hint(self._pause_hint(connected=True))
        self._update_actions()
        self._update_status()
        self.terminal.setFocus()

    def _session_disconnect_safe(self) -> bool:
        """当前传输是否已经暂停并确认，可以关闭串口而暂不取消。"""
        worker = self.worker
        if worker is None:
            return False
        session = getattr(worker, "session", None)
        return bool(getattr(session, "disconnect_safe", False))

    def _pause_hint(self, connected: bool) -> str:
        worker = self.worker
        session = getattr(worker, "session", None) if worker is not None else None
        local_control = bool(getattr(session, "supports_pause", False))
        resume_label = str(getattr(session, "resume_label", "继续"))
        if connected:
            if local_control:
                return f"已暂停（已重新连接，点“{resume_label}”恢复传输）"
            return "已暂停（已重新连接，等待发送方继续）"
        if local_control:
            return f"已暂停（串口已断开，重新连接后点“{resume_label}”）"
        return "已暂停（串口已断开，重新连接后等待发送方继续）"

    def _disconnect(self) -> None:
        if not self.transport.is_open and self.worker is None:
            return
        safe_pause = self._session_disconnect_safe()
        if self.worker is not None and self.worker.isRunning() and not safe_pause:
            answer = QMessageBox.question(
                self, "断开串口",
                "当前正在传输，确定要断开吗？传输将中断。",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes:
                return
            worker = self.worker
            worker.cancel()
            worker.wait(2000)
        self.transport.close()
        self.terminal.input_enabled = True
        self.terminal.append_message("串口已断开", "#F59E0B")
        self._sniff_tail = b""
        if safe_pause and self.transfer_dialog is not None:
            self.transfer_dialog.set_pause_hint(self._pause_hint(connected=False))
        self._update_actions()
        self._update_status()

    def _send_terminal(self, data: bytes) -> None:
        if not self.transport.is_open:
            return
        if self.transport.session_active:
            return
        try:
            self.transport.write(data)
        except OSError as exc:
            if not self._error_shown:
                self._error_shown = True
                QMessageBox.critical(self, "串口错误", str(exc))
            self._disconnect()

    # ------------------------------------------------------------------
    # 串口轮询：终端显示 + 自动接收 ZMODEM / DPUART
    # ------------------------------------------------------------------
    def _poll_serial(self) -> None:
        if not self.transport.is_open:
            return
        error = self.transport.error
        if error and not self._error_shown:
            self._error_shown = True
            self.terminal.append_message(f"串口异常：{error}", "#EF4444")
            self._disconnect()
            return
        if self.transport.session_active or self._busy:
            return
        data = self.transport.take_rx()
        if not data:
            return
        if self.options.get("auto_receive", True):
            combined = self._sniff_tail + data
            dp_start = find_dpuart_request(combined)
            zm_found = find_zmodem_request(combined)
            start_abs: Optional[int] = None
            kind = ""
            if dp_start is not None:
                start_abs = dp_start
                kind = "dpuart"
            if zm_found is not None:
                zm_start = zm_found[0]
                if start_abs is None or zm_start < start_abs:
                    start_abs = zm_start
                    kind = "zmodem"
            if start_abs is not None:
                display_end = max(0, start_abs - len(self._sniff_tail))
                if display_end:
                    self.terminal.append_bytes(data[:display_end])
                prebuffer = combined[start_abs:]
                self._sniff_tail = b""
                if kind == "dpuart":
                    self.terminal.append_message("检测到 DPUART 请求，自动接收…", "#3B82F6")
                    self._start_dpuart_receive(auto=True, prebuffer=prebuffer)
                else:
                    self.terminal.append_message("检测到 ZMODEM 请求，自动接收…", "#3B82F6")
                    self._start_zmodem_receive(auto=True, prebuffer=prebuffer)
                return
            # DPUART 的 START 帧可能跨多次串口读取，保留足够长的尾部
            self._sniff_tail = combined[-4096:]
            self.terminal.append_bytes(data)
            return
        self._sniff_tail = b""
        self.terminal.append_bytes(data)

    # ------------------------------------------------------------------
    # 会话管理
    # ------------------------------------------------------------------
    def _start_session(
        self,
        session,
        title: str,
        prebuffer: bytes = b"",
        destination: str = "",
        show_dialog: bool = True,
    ) -> None:
        if self._busy:
            QMessageBox.information(self, "传输", "已有传输正在进行，请先等待完成或取消。")
            return
        if not self.transport.is_open:
            QMessageBox.warning(self, "传输", "请先连接串口。")
            return
        try:
            self.transport.begin_session(prebuffer)
            worker = TransferWorker(session)
        except Exception as exc:  # noqa: BLE001
            self.transport.end_session()
            QMessageBox.critical(self, "传输", f"无法开始传输：{exc}")
            return
        self.worker = worker
        self._busy = True
        dialog = None
        if show_dialog:
            dialog = TransferDialog(title, self, destination=destination)
            dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
            dialog.destroyed.connect(
                lambda _=None, d=dialog: self._on_transfer_dialog_destroyed(d)
            )
            self.transfer_dialog = dialog
            dialog.bind(worker)
        else:
            self.transfer_dialog = None
        worker.finished.connect(self._on_worker_finished)
        worker.finished.connect(worker.deleteLater)
        worker.succeeded.connect(self._on_session_success)
        worker.failed.connect(self._on_session_failed)
        worker.cancelled.connect(self._on_session_cancelled)
        worker.pause_ready.connect(self._on_worker_pause_ready)
        self._update_actions()
        self.status_hint.setText(title + "…")
        if dialog is not None:
            dialog.start()
        worker.start()
        self._session_count += 1

    def _on_worker_finished(self) -> None:
        try:
            self.transport.end_session()
        except Exception:
            pass
        if self.transport.is_open:
            leftover = self.transport.take_rx()
            if leftover:
                self.terminal.append_bytes(leftover)
        worker = self.worker
        session = getattr(worker, "session", None) if worker is not None else None
        if isinstance(session, DpuartBatchSender):
            try:
                self._dpuart_last_states = session.job_states()
            except Exception:
                pass
        self._busy = False
        self.worker = None
        self._sniff_tail = b""
        self._update_actions()
        self._update_stats()
        self._refresh_dpuart_jobs()
        self.status_hint.setText("就绪")

    def _on_session_success(self, result: TransferResult) -> None:
        self.terminal.append_message(format_transfer_summary(result), "#22C55E")

    def _on_session_failed(self, message: str) -> None:
        short = message.splitlines()[0] if message else "未知错误"
        self.terminal.append_message(f"传输失败：{short[:240]}", "#EF4444")

    def _on_session_cancelled(self) -> None:
        session = getattr(self.worker, "session", None)
        if getattr(session, "remote_cancelled", False):
            self.terminal.append_message(
                "接收端已取消传输：已停止发送并重置发送状态", "#F59E0B"
            )
        else:
            self.terminal.append_message("传输已取消", "#F59E0B")

    def _on_worker_pause_ready(self, ready: bool) -> None:
        """暂停握手状态变化：没有进度窗口时在状态栏提示可断开串口。"""
        if self.transfer_dialog is not None:
            return
        if ready:
            session = getattr(self.worker, "session", None)
            label = str(getattr(session, "resume_label", "继续"))
            self.status_hint.setText(
                f"已暂停，可断开串口；重新连接后点“{label}”"
            )
        elif self.worker is not None:
            self.status_hint.setText("就绪")

    def _on_transfer_dialog_destroyed(self, dialog=None) -> None:
        if self.transfer_dialog is dialog:
            self.transfer_dialog = None
            self._update_actions()

    def _stop_transfer(self) -> None:
        if self._busy and self.worker is not None:
            self.status_hint.setText("正在停止当前传输…")
            self.worker.cancel()
            if self.transfer_dialog is not None:
                self.transfer_dialog._cancel_or_close()

    def _start_zmodem_receive(
        self, auto: bool = False, prebuffer: bytes = b"", directory: Optional[str] = None
    ) -> None:
        if self._busy:
            return
        if directory is None:
            directory = self._receive_dir("ZMODEM 接收")
            if not directory:
                return
        session = ZmodemReceiver(
            self.transport,
            directory,
            overwrite=bool(self.options.get("overwrite", False)),
            start_timeout=120.0,
            escape_controls=(self.serial_config.flow == "xonxoff"),
        )
        title = "ZMODEM 接收（自动）" if auto else "ZMODEM 接收"
        self._start_session(session, title, prebuffer=prebuffer, destination=directory)

    def _start_zmodem_send(
        self,
        paths: list[str],
        remote_command: str,
        names: Optional[dict[str, str]] = None,
    ) -> None:
        paths = [p for p in paths if os.path.isfile(p)]
        if not paths:
            QMessageBox.warning(self, "ZMODEM 上传", "没有有效的待上传文件。")
            return
        try:
            frame_size = int(self.options.get("frame_size", 4096))
            # 旧版本的默认值是 1024；高波特率下 1KB 一确认会被 USB 延迟拖慢。
            # 仅迁移“旧默认值”，用户显式选择的 256/512/2048 保持不动。
            if frame_size == 1024 and self.serial_config.baudrate >= 460800:
                frame_size = 4096
                self.options["frame_size"] = 4096
                self.settings.setValue("options/frame_size", 4096)
            session = ZmodemSender(
                self.transport,
                paths,
                remote_command=remote_command,
                handshake_timeout=float(self.options.get("handshake_timeout", 20)),
                frame_size=frame_size,
                names=names,
            )
        except Exception as exc:  # noqa: BLE001
            QMessageBox.critical(self, "ZMODEM 上传", f"无法开始上传：{exc}")
            return
        self._start_session(session, "ZMODEM 上传")

    # ------------------------------------------------------------------
    # 各传输菜单
    # ------------------------------------------------------------------
    def _require_connection(self) -> bool:
        if not self.transport.is_open:
            QMessageBox.warning(self, "传输", "请先连接串口。")
            return False
        if self._busy:
            QMessageBox.information(self, "传输", "已有传输正在进行。")
            return False
        return True

    def _receive_dir(self, title: str = "接收") -> Optional[str]:
        """返回所有接收协议共用的默认目录，必要时创建。"""
        configured = str(self.options.get("download_dir", "") or "").strip()
        directory = os.path.expanduser(configured or _default_download_dir())
        directory = os.path.normpath(directory)
        try:
            os.makedirs(directory, exist_ok=True)
        except OSError as exc:
            QMessageBox.critical(
                self, title,
                f"无法创建接收目录：\n{directory}\n{exc}\n\n"
                "请到“工具 → 选项 → 接收”里换一个可写目录。",
            )
            return None
        if directory != self.options.get("download_dir"):
            self.options["download_dir"] = directory
        return directory

    def _send_ascii(self) -> None:
        if not self._require_connection():
            return
        dialog = AsciiSendDialog(self)
        if dialog.exec() != AsciiSendDialog.DialogCode.Accepted:
            return
        path, newline, line_delay, char_delay = dialog.values()
        self._start_ascii(path, newline, line_delay, char_delay)

    def _start_ascii(self, path: str, newline: str = "none",
                     line_delay: float = 0.0, char_delay: float = 0.0) -> None:
        try:
            session = AsciiSender(self.transport, path, newline=newline,
                                  line_delay=line_delay, char_delay=char_delay)
        except Exception as exc:  # noqa: BLE001
            QMessageBox.critical(self, "发送 ASCII", str(exc))
            return
        self._start_session(session, "ASCII 发送")

    def _recv_ascii(self) -> None:
        if not self._require_connection():
            return
        directory = self._receive_dir("ASCII 接收")
        if not directory:
            return
        default = os.path.join(directory, "ascii_receive.txt")
        path, _ = QFileDialog.getSaveFileName(self, "接收 ASCII 到文件", default,
                                              "文本文件 (*.txt);;所有文件 (*.*)")
        if not path:
            return
        folder, name = os.path.split(path)
        session = RawReceiver(self.transport, folder, name, overwrite=True)
        self._start_session(session, "ASCII 接收", destination=path)

    def _send_binary(self) -> None:
        if not self._require_connection():
            return
        path, _ = QFileDialog.getOpenFileName(self, "选择要发送的文件", "",
                                              "所有文件 (*.*)")
        if not path:
            return
        self._start_binary(path)

    def _start_binary(self, path: str) -> None:
        try:
            session = BinarySender(self.transport, path)
        except Exception as exc:  # noqa: BLE001
            QMessageBox.critical(self, "发送二进制", str(exc))
            return
        self._start_session(session, "二进制发送")

    def _send_kermit(self) -> None:
        if not self._require_connection():
            return
        paths, _ = QFileDialog.getOpenFileNames(self, "选择 Kermit 发送文件", "",
                                                "所有文件 (*.*)")
        if not paths:
            return
        self._start_kermit(paths)

    def _start_kermit(self, paths: list[str]) -> None:
        try:
            session = KermitSender(self.transport, paths)
        except Exception as exc:  # noqa: BLE001
            QMessageBox.critical(self, "Kermit 发送", str(exc))
            return
        self._start_session(session, "Kermit 发送")

    def _recv_kermit(self) -> None:
        if not self._require_connection():
            return
        directory = self._receive_dir("Kermit 接收")
        if not directory:
            return
        session = KermitReceiver(self.transport, directory,
                                 overwrite=bool(self.options.get("overwrite", False)),
                                 start_timeout=300.0)
        self._start_session(session, "Kermit 接收", destination=directory)

    def _send_xmodem(self) -> None:
        if not self._require_connection():
            return
        path, _ = QFileDialog.getOpenFileName(self, "选择 Xmodem 发送文件", "",
                                              "所有文件 (*.*)")
        if not path:
            return
        self._start_xmodem(path)

    def _start_xmodem(self, path: str) -> None:
        try:
            session = XmodemSender(self.transport, path)
        except Exception as exc:  # noqa: BLE001
            QMessageBox.critical(self, "Xmodem 发送", str(exc))
            return
        self._start_session(session, "XMODEM 发送")

    def _recv_xmodem(self) -> None:
        if not self._require_connection():
            return
        directory = self._receive_dir("XMODEM 接收")
        if not directory:
            return
        stamp = time.strftime("%Y%m%d_%H%M%S")
        path, _ = QFileDialog.getSaveFileName(
            self, "Xmodem 接收文件另存为",
            os.path.join(directory, f"xmodem_{stamp}.bin"), "所有文件 (*.*)"
        )
        if not path:
            return
        folder, name = os.path.split(path)
        session = XmodemReceiver(self.transport, folder, name, overwrite=True)
        self._start_session(session, "XMODEM 接收", destination=path)

    def _send_ymodem(self) -> None:
        if not self._require_connection():
            return
        paths, _ = QFileDialog.getOpenFileNames(self, "选择 Ymodem 发送文件", "",
                                                "所有文件 (*.*)")
        if not paths:
            return
        self._start_ymodem(paths)

    def _start_ymodem(self, paths: list[str]) -> None:
        try:
            session = YmodemSender(self.transport, paths)
        except Exception as exc:  # noqa: BLE001
            QMessageBox.critical(self, "Ymodem 发送", str(exc))
            return
        self._start_session(session, "YMODEM 发送")

    def _recv_ymodem(self) -> None:
        if not self._require_connection():
            return
        directory = self._receive_dir("Ymodem 接收")
        if not directory:
            return
        session = YmodemReceiver(self.transport, directory,
                                 overwrite=bool(self.options.get("overwrite", False)))
        self._start_session(session, "YMODEM 接收", destination=directory)

    # ------------------------------------------------------------------
    # DPUART
    # ------------------------------------------------------------------
    def _dpuart_ack_timeout(self, packet_size: int) -> float:
        """按波特率和包大小给出确认超时，低波特率大包时不会误判超时。"""
        baud = max(1, int(self.serial_config.baudrate or 0))
        return max(5.0, packet_size * 10.0 / baud * 3.0 + 2.0)

    def _send_dpuart(self) -> None:
        if not self._require_connection():
            return
        path, _ = QFileDialog.getOpenFileName(
            self, "选择 DPUART 发送文件", "", "所有文件 (*.*)"
        )
        if not path:
            return
        self._start_dpuart(path)

    def _start_dpuart(
        self,
        paths: str | list[str],
        show_dialog: bool = True,
        names: Optional[dict[str, str]] = None,
    ) -> None:
        if isinstance(paths, str):
            paths = [paths]
        files = [p for p in paths if os.path.isfile(p)]
        if not files:
            QMessageBox.warning(self, "DPUART 发送", "没有有效的待发送文件。")
            return
        try:
            packet_size = int(self.options.get("dpuart_packet_size", 4096))
            session = DpuartBatchSender(
                self.transport,
                paths=files,
                packet_size=packet_size,
                start_timeout=600.0,
                ack_timeout=self._dpuart_ack_timeout(packet_size),
                names=names,
            )
        except Exception as exc:  # noqa: BLE001
            QMessageBox.critical(self, "DPUART 发送", f"无法开始发送：{exc}")
            return
        self._start_session(
            session, "DPUART 发送", show_dialog=show_dialog
        )
        self._refresh_dpuart_jobs()

    def _recv_dpuart(self) -> None:
        if not self._require_connection():
            return
        self._start_dpuart_receive(auto=False)

    def _start_dpuart_receive(
        self, auto: bool = False, prebuffer: bytes = b"", directory: Optional[str] = None
    ) -> None:
        if self._busy:
            return
        if directory is None:
            directory = self._receive_dir("DPUART 接收")
            if not directory:
                return
        session = DpuartBatchReceiver(
            self.transport,
            directory,
            overwrite=bool(self.options.get("overwrite", False)),
            start_timeout=600.0,
        )
        title = "DPUART 接收（自动）" if auto else "DPUART 接收"
        self._start_session(session, title, prebuffer=prebuffer, destination=directory)

    def _recv_zmodem(self) -> None:
        if not self._require_connection():
            return
        self._start_zmodem_receive(auto=False)

    # ------------------------------------------------------------------
    # 快速发送面板
    # ------------------------------------------------------------------
    def _set_quick_dock_visible(self, visible: bool) -> None:
        self.quick_dock.setVisible(bool(visible))

    def _quick_state_changed(self, paths, unchecked) -> None:
        """面板里增删、勾选、排序后立即落盘，重启后与上次一致。"""
        protocol = self.quick_dock.current_protocol()
        normalized = [os.path.normpath(p) for p in paths]
        if protocol == "dpuart":
            self.dpuart_upload_paths = normalized
        else:
            self.upload_paths = normalized
        self._remember_unchecked(unchecked, protocol=protocol)
        aliases = self.quick_dock.alias_map()
        self._set_aliases(protocol, aliases)
        # 传输进行中修改别名时，让尚未开始发送的文件使用新名字。
        session = (
            getattr(self.worker, "session", None) if self.worker else None
        )
        if isinstance(session, DpuartBatchSender) and protocol == "dpuart":
            session.update_names(aliases)
        elif isinstance(session, ZmodemSender) and protocol == "zmodem":
            session.update_names(aliases)
        self._save_settings()

    def _quick_protocol_changed(self, protocol: str) -> None:
        if protocol not in ("zmodem", "dpuart"):
            protocol = "zmodem"
        self.quick_protocol = protocol
        paths, unchecked = self._upload_fields(protocol)
        self.quick_dock.set_files(paths, unchecked, self._alias_fields(protocol))
        self.settings.setValue("window/quick_protocol", protocol)

    def _show_dpuart_quick_dock(self) -> None:
        """列表上传不弹进度窗口，确保右侧 DPUART 列表可见以显示逐文件进度。"""
        if self.quick_dock.current_protocol() != "dpuart":
            index = self.quick_dock.protocol_combo.findData("dpuart")
            if index >= 0:
                self.quick_dock.protocol_combo.setCurrentIndex(index)
        if not self.quick_dock.isVisible():
            self.quick_dock.setVisible(True)

    def _current_dpuart_manager(self) -> Optional[DpuartBatchSender]:
        worker = self.worker
        if worker is None:
            return None
        session = getattr(worker, "session", None)
        if isinstance(session, DpuartBatchSender):
            return session
        return None

    def _refresh_dpuart_jobs(self) -> None:
        """把多文件发送器的逐文件状态同步到快速发送列表。"""
        manager = self._current_dpuart_manager()
        if manager is None:
            # 批次结束后继续显示完成进度，直到下次上传或列表里移除文件。
            allowed = {file_key(p) for p in self.dpuart_upload_paths}
            states = {
                key: value
                for key, value in self._dpuart_last_states.items()
                if key in allowed
            }
            self._dpuart_last_states = states
        else:
            try:
                states = manager.job_states()
            except Exception:
                states = {}
            self._dpuart_last_states = states
        self.quick_dock.set_job_states(states)

    def _quick_append_dpuart(
        self, paths: list[str], names: Optional[dict[str, str]] = None
    ) -> bool:
        """当前已有 DPUART 多文件发送时，把文件追加到它的队列。"""
        manager = self._current_dpuart_manager()
        if manager is None:
            return False
        added = manager.enqueue_files(list(paths), names=names)
        self._refresh_dpuart_jobs()
        if added == 0:
            QMessageBox.information(
                self, "DPUART 上传",
                "这些文件已经在当前发送队列中，或当前传输正在收尾。",
            )
        return True

    def _quick_send(self, paths) -> None:
        if not paths:
            QMessageBox.information(self, "快速发送", "请先勾选要发送的文件。")
            return
        protocol = self.quick_dock.current_protocol()
        names = self.quick_dock.alias_map()
        if protocol == "dpuart":
            manager = self._current_dpuart_manager()
            if manager is not None:
                if not self.transport.is_open:
                    QMessageBox.warning(self, "DPUART 上传", "请先连接串口。")
                    return
                self._quick_append_dpuart(list(paths), names=names)
                return
            if not self._require_connection():
                return
            self._start_dpuart(list(paths), show_dialog=False, names=names)
            return
        if not self._require_connection():
            return
        self._start_zmodem_send(
            list(paths), self.options.get("remote_command", ""), names=names
        )

    def _quick_send_file(self, path: str) -> None:
        """快速发送列表里点击某个文件的“发送”。"""
        if self.quick_dock.current_protocol() != "dpuart":
            return
        if not os.path.isfile(path):
            QMessageBox.warning(self, "DPUART 上传", f"文件不存在：\n{path}")
            return
        names = self.quick_dock.alias_map()
        manager = self._current_dpuart_manager()
        if manager is not None:
            if not self.transport.is_open:
                QMessageBox.warning(self, "DPUART 上传", "请先连接串口。")
                return
            self._quick_append_dpuart([path], names=names)
            return
        if not self._require_connection():
            return
        self._start_dpuart([path], show_dialog=False, names=names)

    def _quick_pause_file(self, path: str) -> None:
        manager = self._current_dpuart_manager()
        if manager is None:
            return
        manager.pause_file(path)
        self._refresh_dpuart_jobs()

    def _quick_resume_file(self, path: str) -> None:
        manager = self._current_dpuart_manager()
        if manager is None:
            return
        manager.resume_file(path)
        self._refresh_dpuart_jobs()

    def _toggle_dpuart_pause_all(self) -> None:
        manager = self._current_dpuart_manager()
        if manager is None:
            return
        if manager.paused:
            manager.request_resume()
        else:
            manager.request_pause()
        self.quick_dock.set_dpuart_paused(bool(manager.paused))
        self._update_actions()
        self._refresh_dpuart_jobs()

    def _checked_upload_paths(self, protocol: str = "zmodem") -> list[str]:
        """上传列表里当前勾选的文件，排除上次取消勾选的。"""
        paths, unchecked = self._upload_fields(protocol)
        skipped = {os.path.normcase(os.path.abspath(p)) for p in unchecked}
        return [p for p in paths
                if os.path.normcase(os.path.abspath(p)) not in skipped]

    def _start_zmodem_upload(self) -> None:
        if not self._require_connection():
            return
        if not self.upload_paths:
            self._open_upload_list()
            return
        paths = self._checked_upload_paths()
        if not paths:
            QMessageBox.information(
                self, "ZMODEM 上传",
                "上传列表里的文件都没勾选，请先在“Zmodem 上传列表…”里勾选要发送的文件。",
            )
            self._open_upload_list()
            return
        self._start_zmodem_send(
            paths,
            self.options.get("remote_command", ""),
            names=self._aliases_for_paths("zmodem", paths),
        )

    def _save_upload_dialog(self, dialog: ZmodemUploadDialog) -> bool:
        """保存上传列表的改动（列表、勾选、远端命令），返回是否要立即发送。"""
        protocol = getattr(dialog, "protocol", "zmodem")
        paths = list(dialog.paths)
        unchecked = dialog.unchecked_paths()
        if protocol == "dpuart":
            self.dpuart_upload_paths = paths
            self._remember_unchecked(unchecked, protocol="dpuart")
        else:
            self.upload_paths = paths
            self._remember_unchecked(unchecked)
            self.options["remote_command"] = dialog.remote_command
        allowed = {file_key(path) for path in paths}
        aliases = {
            key: alias
            for key, alias in dialog.aliases().items()
            if key in allowed
        }
        self._set_aliases(protocol, aliases)
        self._save_settings()
        if self.quick_dock.current_protocol() == protocol:
            self.quick_dock.set_files(paths, unchecked, aliases)
        return bool(dialog.start_transfer)

    def _open_quick_upload_list(self) -> None:
        self._open_upload_dialog(self.quick_dock.current_protocol())

    def _open_upload_dialog(self, protocol: str) -> None:
        if protocol == "dpuart":
            dialog = DpuartUploadDialog(
                self.dpuart_upload_paths,
                self,
                unchecked=self.dpuart_unchecked_paths,
                aliases=self.dpuart_aliases,
            )
        else:
            dialog = ZmodemUploadDialog(
                self.upload_paths,
                self.options.get("remote_command", ""),
                self,
                unchecked=self.unchecked_paths,
                aliases=self.upload_aliases,
            )
        if dialog.exec() != ZmodemUploadDialog.DialogCode.Accepted:
            # 取消：本次的添加、移出、勾选改动全部作废
            return
        # “确定”和“开始上传”都会保存列表、勾选与远端命令
        if not self._save_upload_dialog(dialog):
            return
        if not self._require_connection():
            return
        paths = list(dialog.selected)
        names = self._aliases_for_paths(protocol, paths)
        if protocol == "dpuart":
            self._show_dpuart_quick_dock()
            self._start_dpuart(paths, show_dialog=False, names=names)
        else:
            self._start_zmodem_send(paths, dialog.remote_command, names=names)

    def _open_upload_list(self) -> None:
        self._open_upload_dialog("zmodem")

    def _open_dpuart_upload_list(self) -> None:
        self._open_upload_dialog("dpuart")

    def _start_dpuart_upload(self) -> None:
        if not self._require_connection():
            return
        if not self.dpuart_upload_paths:
            self._open_dpuart_upload_list()
            return
        paths = self._checked_upload_paths("dpuart")
        if not paths:
            QMessageBox.information(
                self, "DPUART 上传",
                "上传列表里的文件都没勾选，请先在“DPUART 上传列表…”里勾选要发送的文件。",
            )
            self._open_dpuart_upload_list()
            return
        self._show_dpuart_quick_dock()
        self._start_dpuart(
            paths,
            show_dialog=False,
            names=self._aliases_for_paths("dpuart", paths),
        )

    def _send_script(self) -> None:
        if not self._require_connection():
            return
        path, _ = QFileDialog.getOpenFileName(self, "选择脚本/命令文本", "",
                                              "文本文件 (*.txt *.log *.ini *.cfg *.sh);;所有文件 (*.*)")
        if not path:
            return
        try:
            session = AsciiSender(self.transport, path, newline="crlf",
                                  line_delay=0.15, char_delay=0.0)
        except Exception as exc:  # noqa: BLE001
            QMessageBox.critical(self, "发送脚本", str(exc))
            return
        self._start_session(session, "发送脚本")

    # ------------------------------------------------------------------
    # 拖放：文件直接加入右侧“快速发送”列表，不自动发送
    # ------------------------------------------------------------------
    @staticmethod
    def _dropped_local_files(mime) -> list[str]:
        if not mime.hasUrls():
            return []
        files = []
        for url in mime.urls():
            if not url.isLocalFile():
                continue
            path = os.path.normpath(url.toLocalFile())
            if os.path.exists(path):
                files.append(path)
        return files

    def dragEnterEvent(self, event) -> None:  # noqa: N802 - Qt 接口
        if self._dropped_local_files(event.mimeData()):
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragMoveEvent(self, event) -> None:  # noqa: N802 - Qt 接口
        if self._dropped_local_files(event.mimeData()):
            event.acceptProposedAction()
        else:
            event.ignore()

    def dropEvent(self, event) -> None:  # noqa: N802 - Qt 接口
        paths = self._dropped_local_files(event.mimeData())
        event.acceptProposedAction()
        if paths:
            self._handle_dropped_files(paths)

    def _handle_dropped_files(self, paths: list[str]) -> None:
        files = [p for p in paths if os.path.isfile(p)]
        skipped = len(paths) - len(files)
        if not files:
            QMessageBox.information(
                self, "拖放",
                "拖入的内容里没有可添加的文件。\n暂不支持直接拖入文件夹，请拖入文件。",
            )
            return
        # 拖进主窗口只负责把文件加入右侧列表，不弹协议选择框，也不自动
        # 开始发送。当前协议列表决定落到 ZMODEM 还是 DPUART。
        if not self.quick_dock.isVisible():
            self.quick_dock.setVisible(True)
        label = "DPUART" if self.quick_dock.current_protocol() == "dpuart" else "ZMODEM"
        added = self.quick_dock.add_files(files)
        if added:
            message = f"已添加 {added} 个文件到 {label} 快速发送列表"
            self.status_hint.setText(message)
            self.terminal.append_message(message, "#22C55E")
        else:
            self.status_hint.setText(f"这些文件已在 {label} 快速发送列表中")
        if skipped:
            self.terminal.append_message(
                f"已忽略 {skipped} 个文件夹（只能拖入文件）", "#F59E0B"
            )

    def _send_files_via(self, protocol: str, paths: list[str],
                        remote_command: str = "") -> None:
        files = [p for p in paths if os.path.isfile(p)]
        if not files:
            QMessageBox.warning(self, "发送文件", "没有有效的文件可发送。")
            return
        if protocol == "zmodem":
            self.options["remote_command"] = remote_command
            self.settings.setValue("options/remote_command", remote_command)
            self._start_zmodem_send(files, remote_command)
        elif protocol == "dpuart":
            self._start_dpuart(files)
        elif protocol == "ymodem":
            self._start_ymodem(files)
        elif protocol == "xmodem":
            self._start_xmodem(files[0])
        elif protocol == "kermit":
            self._start_kermit(files)
        elif protocol == "binary":
            self._start_binary(files[0])
        elif protocol == "ascii":
            self._start_ascii(files[0], "none", 0.0, 0.0)
        else:
            QMessageBox.warning(self, "发送文件", f"不支持的协议：{protocol}")

    # ------------------------------------------------------------------
    # 工具
    # ------------------------------------------------------------------
    def _open_serial_settings(self) -> None:
        dialog = SerialSettingsDialog(self.serial_config, self)
        if dialog.exec() != SerialSettingsDialog.DialogCode.Accepted:
            return
        was_open = self.transport.is_open
        if was_open:
            self._disconnect()
        self.serial_config = dialog.get_config()
        self._fill_ports()
        self._select_baud(self.serial_config.baudrate)
        index = self.port_combo.findData(self.serial_config.port)
        if index >= 0:
            self.port_combo.setCurrentIndex(index)
        self._save_settings()
        if was_open:
            self._connect()

    def _open_options(self) -> None:
        dialog = OptionsDialog(self.options, self)
        if dialog.exec() != OptionsDialog.DialogCode.Accepted:
            return
        self.options = dialog.values()
        self._apply_options()
        self._save_settings()

    def _apply_options(self) -> None:
        if not hasattr(self, "terminal"):
            return
        self.terminal.encoding = str(self.options.get("encoding", "utf-8"))
        self.terminal.strip_ansi_enabled = bool(self.options.get("strip_ansi", True))
        self.terminal.local_echo = bool(self.options.get("local_echo", False))
        self.terminal.set_font_size(float(self.options.get("font_size", 10.5)))
        self.terminal.reset_decoder()
        try:
            os.makedirs(self.options.get("download_dir", _default_download_dir()), exist_ok=True)
        except OSError:
            pass

    def _open_tftp(self) -> None:
        if self.tftp_dialog is not None:
            self.tftp_dialog.show()
            self.tftp_dialog.raise_()
            self.tftp_dialog.activateWindow()
            return
        self.tftp_dialog = TftpDialog(
            self.options.get("download_dir", _default_download_dir()),
            69,
            True,
            self,
        )
        self.tftp_dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.tftp_dialog.destroyed.connect(self._on_tftp_destroyed)
        self.tftp_dialog.show()

    def _on_tftp_destroyed(self, _obj=None) -> None:
        self.tftp_dialog = None

    def _toggle_top(self, checked: bool) -> None:
        self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, checked)
        self.show()

    def _clear_terminal(self) -> None:
        self._sniff_tail = b""
        self.terminal.clear_screen()

    def _open_help(self) -> None:
        HelpDialog(self).exec()

    def _about(self) -> None:
        from PyQt6.QtCore import QT_VERSION_STR, PYQT_VERSION_STR
        QMessageBox.about(
            self, "关于",
            f"<h3>{__app_name__} {__version__}</h3>"
            "<p>基于 PyQt6 的串口终端与文件传输工具。</p>"
            "<p>支持 ZMODEM（自动接收/自动上传）、DPUART（可暂停断线续传）、"
            "XMODEM、YMODEM、Kermit、ASCII、二进制和 TFTP。</p>"
            f"<p>Qt {QT_VERSION_STR} · PyQt {PYQT_VERSION_STR} · pyserial {serial.VERSION}</p>"
        )

    # ------------------------------------------------------------------
    # 状态
    # ------------------------------------------------------------------
    def _update_actions(self) -> None:
        connected = self.transport.is_open
        busy = self._busy
        for action in self.transfer_actions:
            action.setEnabled(connected and not busy)
        self.act_start_upload.setEnabled(connected and not busy)
        self.act_recv_zmodem.setEnabled(connected and not busy)
        self.act_upload_list.setEnabled(not busy)
        self.act_dpuart_upload_list.setEnabled(not busy)
        paused_reconnect = busy and not connected and self._session_disconnect_safe()
        self.act_toggle.setEnabled(not busy or paused_reconnect)
        self.act_toggle.setText("断开" if connected else "连接")
        self.connect_button.setText("断开" if connected else "连接")
        self.connect_button.setObjectName("danger" if connected else "primary")
        self.connect_button.style().unpolish(self.connect_button)
        self.connect_button.style().polish(self.connect_button)
        self.port_combo.setEnabled((not connected and not busy) or paused_reconnect)
        self.baud_combo.setEnabled((not connected and not busy) or paused_reconnect)
        self.settings_button.setEnabled(not busy or paused_reconnect)
        self.act_serial_settings.setEnabled(not busy or paused_reconnect)
        self.act_options.setEnabled(not busy)
        self.act_stop.setEnabled(busy)
        self.terminal.input_enabled = not busy
        worker_session = getattr(self.worker, "session", None) if self.worker else None
        dpuart_batch_active = isinstance(worker_session, DpuartBatchSender)
        dpuart_paused = bool(
            dpuart_batch_active and getattr(worker_session, "paused", False)
        )
        self.quick_dock.set_dialog_open(self.transfer_dialog is not None)
        self.quick_dock.set_dpuart_paused(dpuart_paused)
        self.quick_dock.set_runtime_state(connected, busy, dpuart_batch_active)
        if connected:
            cfg = self.transport.config or self.serial_config
            self.status_port.setText(
                f"{cfg.port} · {cfg.baudrate} {cfg.bytesize}{cfg.parity}{int(cfg.stopbits)}"
            )
        else:
            self.status_port.setText("COM—")

    def _update_status(self) -> None:
        if self.transport.is_open:
            self.state_dot.setStyleSheet("color: #16A34A; font-size: 14px;")
            cfg = self.transport.config or self.serial_config
            self.state_label.setText(f"已连接 {cfg.port}")
        else:
            self.state_dot.setStyleSheet("color: #9CA3AF; font-size: 14px;")
            self.state_label.setText("未连接")
        self._update_actions()
        self._update_connection_bar_layout()

    def _update_stats(self) -> None:
        self.status_rx.setText(f"RX {human_size(self.transport.rx_bytes)}")
        self.status_tx.setText(f"TX {human_size(self.transport.tx_bytes)}")
        if self.transport.error and self.transport.is_open and not self._error_shown:
            self._error_shown = True
            self.terminal.append_message(f"串口异常：{self.transport.error}", "#EF4444")
            self._disconnect()

    # ------------------------------------------------------------------
    # 关闭
    # ------------------------------------------------------------------
    def closeEvent(self, event) -> None:
        self._save_settings()
        worker = self.worker
        if worker is not None and worker.isRunning():
            worker.cancel()
            worker.wait(5000)
            if worker.isRunning():
                worker.terminate()
                worker.wait(1000)
        self.worker = None
        self.transport.close()
        if self.tftp_dialog is not None:
            try:
                self.tftp_dialog.close()
            except Exception:
                pass
        event.accept()
