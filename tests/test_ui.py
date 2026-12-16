"""离屏 UI 冒烟测试（不依赖真实串口）。"""

import os
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))
sys.path.insert(0, str(BASE / "libs"))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QPA_FONTDIR", r"C:\Windows\Fonts")
os.environ["SERIALTRANSFER_CONFIG"] = str(BASE / ".tmp" / "ui_test_settings.ini")

from PyQt6.QtCore import QMimeData, QPointF, Qt, QUrl
from PyQt6.QtGui import QDropEvent, QPalette
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import (
    QApplication,
    QInputDialog,
    QMessageBox,
    QTabWidget,
)

from serialtransfer.app import create_application
from serialtransfer.core.common import (
    TransferResult,
    file_key,
    format_duration,
    format_transfer_summary,
)
from serialtransfer.core.protocols.base import TransferSession
from serialtransfer.core.protocols.dpuart import (
    F_START,
    DpuartReceiver,
    DpuartSender,
    encode_frame,
)
from serialtransfer.core.protocols.dpuart_batch import DpuartBatchSender
from serialtransfer.core.protocols.kermit import KermitReceiver
from serialtransfer.core.protocols.ymodem import YmodemReceiver
from serialtransfer.core.protocols.zmodem import ZmodemReceiver
from serialtransfer.core.serial_transport import MAX_BAUDRATE, MIN_BAUDRATE, SerialConfig
from serialtransfer.ui.dialogs import (
    AsciiSendDialog,
    DpuartUploadDialog,
    OptionsDialog,
    ProtocolChooseDialog,
    SerialSettingsDialog,
    TransferDialog,
    ZmodemUploadDialog,
)
from serialtransfer.ui.aliases import alias_error
from serialtransfer.ui.main_window import MainWindow
from serialtransfer.ui.quick_send import _PROGRESS_ROLE, QuickSendDock
from serialtransfer.ui.terminal import TerminalView
from serialtransfer.ui.theme import APP_QSS
from serialtransfer.ui.workers import TransferWorker
from tests.tmpdir import make_temp_dir, remove_temp_dir


class TestUI(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app, cls.window = create_application([])
        cls.window.show()
        cls.app.processEvents()

    @classmethod
    def tearDownClass(cls):
        cls.window.close()
        cls.app.processEvents()

    def test_menus(self):
        titles = [a.text() for a in self.window.menuBar().actions()]
        self.assertEqual(len(titles), 6)
        texts = [a.text() for a in self.window.transfer_actions]
        self.assertIn("发送 ASCII…", texts)
        self.assertIn("启动 Zmodem 上传", texts)
        self.assertIn("发送 Xmodem…", texts)
        self.assertIn("发送 Ymodem…", texts)
        self.assertIn("发送 DPUART…", texts)
        self.assertIn("接收 DPUART…", texts)
        self.assertIn("启动 DPUART 上传", texts)
        self.assertIn("DPUART 上传列表", self.window.act_dpuart_upload_list.text())
        self.assertFalse(self.window.act_start_upload.isEnabled())

    def test_terminal_keys(self):
        terminal = TerminalView()
        received = []
        terminal.send.connect(received.append)
        QTest.keyClick(terminal, Qt.Key.Key_A)
        QTest.keyClick(terminal, Qt.Key.Key_Return)
        QTest.keyClick(terminal, Qt.Key.Key_Up)
        self.assertEqual(received[0], b"a")
        self.assertEqual(received[1], b"\r")
        self.assertEqual(received[2], b"\x1b[A")
        terminal.append_bytes("\x1b[31m红色\x1b[0m\r\n".encode("utf-8"))
        self.assertIn("红色", terminal.toPlainText())

    def test_light_palette_is_used(self):
        """系统深色模式不能把白底窗口上的文字变成白色。"""
        palette = self.app.palette()
        self.assertLess(palette.color(QPalette.ColorRole.WindowText).lightness(), 128)
        self.assertLess(palette.color(QPalette.ColorRole.Text).lightness(), 128)
        self.assertGreater(palette.color(QPalette.ColorRole.Base).lightness(), 200)

        dialog = SerialSettingsDialog(SerialConfig(port="COM1"))
        self.assertLess(
            dialog.port_combo.palette().color(QPalette.ColorRole.Text).lightness(), 128
        )
        self.assertLess(
            dialog.port_combo.palette().color(QPalette.ColorRole.ButtonText).lightness(), 128
        )
        dialog.close()

    def test_baudrate_max_15m(self):
        self.assertEqual(MAX_BAUDRATE, 15_000_000)
        self.assertGreaterEqual(self.window.baud_combo.findText("15000000"), 0)
        validator = self.window.baud_combo.validator()
        self.assertEqual(validator.bottom(), MIN_BAUDRATE)
        self.assertEqual(validator.top(), MAX_BAUDRATE)

        dialog = SerialSettingsDialog(SerialConfig(port="COM1"))
        validator = dialog.baud_combo.validator()
        self.assertEqual(validator.bottom(), MIN_BAUDRATE)
        self.assertEqual(validator.top(), MAX_BAUDRATE)
        dialog.baud_combo.setCurrentText("15000000")
        self.assertEqual(dialog.get_config().baudrate, 15_000_000)
        dialog.close()

    def test_transfer_dialog_shows_destination(self):
        dialog = TransferDialog("Kermit 接收", destination=r"C:\received")
        self.assertIn(r"C:\received", dialog.path_label.text())
        self.assertFalse(dialog.path_label.isHidden())
        dialog.close()

    def test_duration_formatting(self):
        self.assertEqual(format_duration(7.24), "7.2 秒")
        self.assertEqual(format_duration(45), "45 秒")
        self.assertEqual(format_duration(65), "1 分 05 秒")
        self.assertEqual(format_duration(3725), "1 小时 2 分")

        result = TransferResult(
            ["a.bin"], 480 * 1024, "ZMODEM 接收完成：1 个文件，480.00 KB", duration=6.0
        )
        summary = format_transfer_summary(result)
        self.assertIn("用时 6.0 秒", summary)
        self.assertIn("平均 80.00 KB/s", summary)

    def test_worker_reports_duration_and_speed(self):
        """所有协议都通过 Worker 统计用时，界面无需各自实现。"""

        class Dummy(TransferSession):
            def run(self):
                time.sleep(0.12)
                return TransferResult([], 9600, "传输完成")

        worker = TransferWorker(Dummy(None))
        results = []
        worker.succeeded.connect(results.append)
        worker.run()
        self.assertEqual(len(results), 1)
        self.assertGreaterEqual(results[0].duration, 0.1)
        summary = format_transfer_summary(results[0])
        self.assertIn("用时", summary)
        self.assertIn("平均", summary)

    def test_transfer_dialog_shows_protocol(self):
        class Named(TransferSession):
            name = "ZMODEM 接收"

            def run(self):
                return TransferResult([], 0, "完成")

        dialog = TransferDialog("某个标题")
        dialog.bind(TransferWorker(Named(None)))
        self.assertEqual(dialog.protocol_label.text(), "协议：ZMODEM 接收")
        dialog._finish()
        dialog.close()

    def test_transfer_dialog_success_shows_time(self):
        dialog = TransferDialog("测试", destination=r"C:\received")
        dialog._on_success(TransferResult([], 1024 * 1024, "完成", duration=4.0))
        self.assertIn("用时 4.0 秒", dialog.eta_label.text())
        self.assertIn("平均", dialog.eta_label.text())
        dialog.close()

    def test_transfer_dialog_pause_button(self):
        class Pausable(TransferSession):
            supports_pause = True

            def run(self):
                return TransferResult([], 0, "完成")

        session = Pausable(None)
        worker = TransferWorker(session)
        dialog = TransferDialog("上传")
        dialog.bind(worker)
        self.assertFalse(dialog.pause_button.isHidden())
        self.assertTrue(dialog.pause_button.isEnabled())

        dialog.pause_button.click()
        self.assertTrue(session.paused)
        self.assertTrue(dialog.paused)
        self.assertEqual(dialog.pause_button.text(), "继续")
        self.assertIn("已暂停", dialog.status_label.text())

        dialog.pause_button.click()
        self.assertFalse(session.paused)
        self.assertFalse(dialog.paused)
        self.assertEqual(dialog.pause_button.text(), "暂停")
        dialog._finish()
        dialog.close()

    def test_dpuart_dialog_shows_pause_ready_status(self):
        temp = make_temp_dir()
        try:
            source = temp / "a.bin"
            source.write_bytes(b"x")
            sender = DpuartSender(None, str(source))
            worker = TransferWorker(sender)
            dialog = TransferDialog("DPUART 发送")
            dialog.bind(worker)
            self.assertFalse(dialog.pause_button.isHidden())
            dialog.pause_button.click()
            self.assertTrue(sender.paused)
            worker.pause_ready.emit(True)
            self.app.processEvents()
            self.assertIn("可断开串口", dialog.status_label.text())
            self.assertEqual(dialog.protocol_label.text(), "协议：DPUART 发送")
            dialog._finish()
            dialog.close()
        finally:
            remove_temp_dir(temp)

    def test_receive_dialog_has_no_pause_button(self):
        class NotPausable(TransferSession):
            def run(self):
                return TransferResult([], 0, "完成")

        dialog = TransferDialog("接收")
        dialog.bind(TransferWorker(NotPausable(None)))
        self.assertTrue(dialog.pause_button.isHidden())
        self.assertFalse(dialog.pause_button.isEnabled())
        dialog._finish()
        dialog.close()

    def test_disconnect_with_paused_dpuart_does_not_cancel(self):
        """DPUART 暂停握手完成后，断开串口不能取消传输，且要允许重新连接。"""
        window = self.window

        class Session:
            disconnect_safe = True

        class Worker:
            def __init__(self):
                self.session = Session()
                self.cancelled = False

            def isRunning(self):
                return True

            def cancel(self):
                self.cancelled = True

        class Transport:
            def __init__(self):
                self.is_open = True
                self.closed = False
                self.config = None
                self.error = None

            def close(self):
                self.is_open = False
                self.closed = True

        transport = Transport()
        worker = Worker()
        original = (window.transport, window.worker, window._busy,
                    window.transfer_dialog)
        try:
            window.transport = transport
            window.worker = worker
            window._busy = True
            window.transfer_dialog = None
            self.assertTrue(window._session_disconnect_safe())
            window._disconnect()
            self.assertTrue(transport.closed)
            self.assertFalse(worker.cancelled)
            self.assertFalse(transport.is_open)
            self.assertTrue(window.port_combo.isEnabled())
            self.assertTrue(window.baud_combo.isEnabled())
            self.assertTrue(window.act_toggle.isEnabled())
        finally:
            (window.transport, window.worker, window._busy,
             window.transfer_dialog) = original
            window._update_actions()

    def test_worker_excludes_pause_time(self):
        class Waiting(TransferSession):
            supports_pause = True

            def run(self):
                self._wait_if_paused()
                return TransferResult([], 0, "完成")

        session = Waiting(None)
        session.request_pause()
        timer = threading.Timer(0.25, session.request_resume)
        timer.start()
        worker = TransferWorker(session)
        results = []
        worker.succeeded.connect(results.append)
        started = time.monotonic()
        worker.run()
        wall = time.monotonic() - started
        timer.join()
        self.assertEqual(len(results), 1)
        self.assertGreaterEqual(wall, 0.2)
        self.assertLess(results[0].duration, 0.1)
        self.assertGreaterEqual(session.paused_seconds, 0.2)

    def test_connection_bar_no_overlap_when_narrow(self):
        """窗口被压窄时顶部连接栏会隐藏次要内容，布局不再超出可用宽度。"""
        window = self.window
        saved_size = window.size()
        saved_dock = window.quick_dock.isVisible()
        try:
            window.quick_dock.setVisible(True)
            for width in (860, 1000, 1120, 1300):
                window.resize(width, 700)
                for _ in range(3):
                    self.app.processEvents()
                window._update_connection_bar_layout()
                self.assertLessEqual(
                    window.connection_bar.minimumSizeHint().width(),
                    window.connection_bar.width(),
                    f"宽度 {width} 时连接栏仍然过宽",
                )
        finally:
            window.resize(saved_size)
            window.quick_dock.setVisible(saved_dock)
            window._update_status()
            self.app.processEvents()

    def test_serial_settings(self):
        dialog = SerialSettingsDialog(SerialConfig(port="COM1", baudrate=115200))
        config = dialog.get_config()
        self.assertEqual(config.baudrate, 115200)
        self.assertEqual(config.port, "COM1")
        dialog.close()

    def test_upload_dialog(self):
        temp = make_temp_dir()
        try:
            f1 = temp / "a.bin"
            f1.write_bytes(b"x" * 100)
            dialog = ZmodemUploadDialog([str(f1)], "")
            self.assertEqual(dialog.list_widget.count(), 1)
            self.assertTrue(dialog.start_button.isEnabled())
            self.assertEqual(dialog.paths, [str(f1)])
            self.assertEqual(dialog.list_widget.item(0).checkState(), Qt.CheckState.Checked)
            dialog.close()
        finally:
            remove_temp_dir(temp)

    def test_upload_dialog_checkboxes(self):
        """只发送勾选的文件，未勾选的保留在列表里。"""
        temp = make_temp_dir()
        try:
            first = temp / "a.bin"
            first.write_bytes(b"x" * 100)
            second = temp / "b.bin"
            second.write_bytes(b"y" * 200)
            dialog = ZmodemUploadDialog([str(first), str(second)], "")
            self.assertEqual(dialog.checked_paths(), [str(first), str(second)])
            self.assertIn("合计", dialog.total_label.text())

            dialog.list_widget.item(1).setCheckState(Qt.CheckState.Unchecked)
            self.assertEqual(dialog.checked_paths(), [str(first)])
            self.assertEqual(dialog.paths, [str(first), str(second)])
            self.assertIn("已勾选 1 个", dialog.total_label.text())
            self.assertTrue(dialog.start_button.isEnabled())

            dialog.list_widget.item(0).setCheckState(Qt.CheckState.Unchecked)
            self.assertFalse(dialog.start_button.isEnabled())

            warnings = []
            original = QMessageBox.warning
            QMessageBox.warning = staticmethod(
                lambda *args, **kwargs: warnings.append(args[2])
            )
            try:
                dialog._start()
            finally:
                QMessageBox.warning = original
            self.assertEqual(len(warnings), 1)
            self.assertIn("勾选", warnings[0])

            dialog.select_all_button.click()  # 全不选 → 全选
            self.assertEqual(len(dialog.checked_paths()), 2)
            dialog.list_widget.item(1).setCheckState(Qt.CheckState.Unchecked)
            dialog._start()
            self.assertEqual(dialog.selected, [str(first)])
            dialog.close()

            moved = ZmodemUploadDialog([str(first), str(second)], "")
            moved.list_widget.item(1).setCheckState(Qt.CheckState.Unchecked)
            moved.list_widget.setCurrentRow(1)
            moved._move(-1)
            self.assertEqual(moved.checked_paths(), [str(first)])
            moved.close()
        finally:
            remove_temp_dir(temp)

    def test_upload_dialog_remembers_unchecked(self):
        """点“确定”保存勾选，下次打开上传列表时仍是未勾选。"""
        temp = make_temp_dir()
        try:
            first = temp / "a.bin"
            first.write_bytes(b"x" * 100)
            second = temp / "b.bin"
            second.write_bytes(b"y" * 200)
            third = temp / "c.bin"
            third.write_bytes(b"z" * 300)

            dialog = ZmodemUploadDialog([str(first), str(second)], "")
            dialog.list_widget.item(1).setCheckState(Qt.CheckState.Unchecked)
            dialog.ok_button.click()
            self.assertEqual(dialog.result(), ZmodemUploadDialog.DialogCode.Accepted)
            self.assertFalse(dialog.start_transfer)
            self.assertEqual(dialog.unchecked_paths(), [str(second)])

            # 新加入的文件默认勾选，上次取消的仍然取消
            again = ZmodemUploadDialog([str(first), str(second), str(third)], "",
                                       unchecked=dialog.unchecked_paths())
            self.assertEqual(again.checked_paths(), [str(first), str(third)])
            self.assertEqual(again.unchecked_paths(), [str(second)])
            self.assertIn("已勾选 2 个", again.total_label.text())

            # 全不选后点“确定”，状态一并保存
            again.list_widget.item(0).setCheckState(Qt.CheckState.Unchecked)
            again.list_widget.item(2).setCheckState(Qt.CheckState.Unchecked)
            again.ok_button.click()
            self.assertEqual(again.unchecked_paths(), [str(first), str(second), str(third)])

            # 清空列表后不再记住已移除的文件
            cleared = ZmodemUploadDialog([str(first), str(second)], "", unchecked=again.unchecked_paths())
            self.assertEqual(cleared.checked_paths(), [])
            cleared._clear()
            cleared.ok_button.click()
            self.assertEqual(cleared.paths, [])
            self.assertEqual(cleared.unchecked_paths(), [])
        finally:
            remove_temp_dir(temp)

    def test_upload_dialog_ok_saves_removals(self):
        """点“确定”后，被移出的文件不再回到上传列表。"""
        temp = make_temp_dir()
        try:
            first = temp / "a.bin"
            first.write_bytes(b"x" * 100)
            second = temp / "b.bin"
            second.write_bytes(b"y" * 200)

            dialog = ZmodemUploadDialog([str(first), str(second)], "")
            dialog.list_widget.setCurrentRow(1)
            dialog._remove_selected()
            self.assertEqual(dialog.paths, [str(first)])
            dialog.ok_button.click()

            window = self.window
            saved_paths = window.upload_paths
            saved_unchecked = window.unchecked_paths
            saved_aliases = dict(window.upload_aliases)
            saved_command = window.options.get("remote_command", "")
            try:
                self.assertFalse(window._save_upload_dialog(dialog))
                self.assertEqual(window.upload_paths, [str(first)])
                self.assertEqual(window.unchecked_paths, [])
                # 重新打开列表只剩一个文件
                reopened = ZmodemUploadDialog(window.upload_paths, "",
                                             unchecked=window.unchecked_paths)
                self.assertEqual(reopened.paths, [str(first)])
                reopened.close()
            finally:
                window.upload_paths = saved_paths
                window._remember_unchecked(saved_unchecked)
                window.upload_aliases = saved_aliases
                window.options["remote_command"] = saved_command
                window._save_settings()
        finally:
            remove_temp_dir(temp)

    def test_dpuart_upload_dialog_and_save(self):
        """DPUART 有自己的上传列表和勾选状态，不覆盖 ZMODEM 列表。"""
        temp = make_temp_dir()
        try:
            first = temp / "d1.bin"
            first.write_bytes(b"x" * 100)
            second = temp / "d2.bin"
            second.write_bytes(b"y" * 200)
            dialog = DpuartUploadDialog(
                [str(first), str(second)], unchecked=[str(second)],
                aliases={str(first): "D 别名"},
            )
            self.assertEqual(dialog.protocol, "dpuart")
            self.assertEqual(dialog.windowTitle(), "DPUART 上传列表")
            self.assertEqual(dialog.checked_paths(), [str(first)])
            self.assertIn("D 别名", dialog.list_widget.item(0).text())

            window = self.window
            saved = (
                list(window.upload_paths),
                list(window.unchecked_paths),
                list(window.dpuart_upload_paths),
                list(window.dpuart_unchecked_paths),
                dict(window.upload_aliases),
                dict(window.dpuart_aliases),
            )
            try:
                dialog._start()
                self.assertTrue(dialog.start_transfer)
                self.assertTrue(window._save_upload_dialog(dialog))
                self.assertEqual(window.dpuart_upload_paths, [str(first), str(second)])
                self.assertEqual(window.dpuart_unchecked_paths, [str(second)])
                self.assertEqual(
                    window.dpuart_aliases.get(file_key(str(first))), "D 别名"
                )
                self.assertEqual(window.upload_paths, saved[0])
                self.assertEqual(window.unchecked_paths, saved[1])
                self.assertEqual(
                    window._load_upload_list("dpuart"), [str(first), str(second)]
                )
                self.assertEqual(window._load_unchecked("dpuart"), [str(second)])
            finally:
                (window.upload_paths, window.unchecked_paths,
                 window.dpuart_upload_paths, window.dpuart_unchecked_paths) = saved[:4]
                window.upload_aliases = saved[4]
                window.dpuart_aliases = saved[5]
                window._save_settings()
        finally:
            remove_temp_dir(temp)

    def test_upload_dialog_alias_edit_and_save(self):
        """上传列表对话框也能起别名，保存后同步到快速发送列表和配置。"""
        temp = make_temp_dir()
        window = self.window
        saved = (
            window.quick_protocol,
            list(window.upload_paths),
            list(window.unchecked_paths),
            dict(window.upload_aliases),
            window.quick_dock.isVisible(),
        )
        try:
            dir_a = temp / "a"
            dir_b = temp / "b"
            dir_a.mkdir()
            dir_b.mkdir()
            first = dir_a / "same.bin"
            second = dir_b / "same.bin"
            first.write_bytes(b"a" * 20)
            second.write_bytes(b"b" * 30)
            window.quick_protocol = "zmodem"
            window.quick_dock.set_protocol("zmodem")
            window.quick_dock.set_files([], [], {})
            window.quick_dock.setVisible(True)

            dialog = ZmodemUploadDialog(
                [str(first), str(second)], "",
                aliases={str(first): "同名A"},
            )
            self.assertIn("同名A", dialog.list_widget.item(0).text())
            self.assertFalse(dialog.alias_button.isEnabled())

            dialog.list_widget.setCurrentRow(1)
            self.assertTrue(dialog.alias_button.isEnabled())
            with mock.patch.object(
                QInputDialog, "getText", return_value=("同名B", True)
            ):
                dialog.alias_button.click()
            self.assertIn("同名B", dialog.list_widget.item(1).text())
            self.assertEqual(
                dialog.aliases().get(file_key(str(second))), "同名B"
            )

            dialog.list_widget.setCurrentRow(0)
            with mock.patch.object(
                QInputDialog, "getText", return_value=("", True)
            ):
                dialog.list_widget.itemDoubleClicked.emit(
                    dialog.list_widget.item(0)
                )
            self.assertIn("same.bin", dialog.list_widget.item(0).text())
            self.assertNotIn("同名A", dialog.list_widget.item(0).text())

            window._save_upload_dialog(dialog)
            self.assertEqual(
                window.upload_aliases.get(file_key(str(second))), "同名B"
            )
            self.assertNotIn(file_key(str(first)), window.upload_aliases)
            self.assertEqual(window.quick_dock.alias_for(str(second)), "同名B")
            self.assertEqual(
                window._load_aliases("zmodem").get(file_key(str(second))),
                "同名B",
            )
            dialog.close()
        finally:
            window.quick_protocol = saved[0]
            window.upload_paths = saved[1]
            window.unchecked_paths = saved[2]
            window.upload_aliases = saved[3]
            window.quick_dock.set_protocol(saved[0])
            paths, unchecked = window._upload_fields(saved[0])
            window.quick_dock.set_files(
                paths, unchecked, window._alias_fields(saved[0])
            )
            window.quick_dock.setVisible(saved[4])
            window._save_settings()
            remove_temp_dir(temp)

    def test_quick_send_switches_protocol_lists(self):
        """快速发送面板切换协议时，换入该协议自己的列表与勾选状态。"""
        temp = make_temp_dir()
        window = self.window
        saved = (
            window.quick_protocol,
            list(window.upload_paths),
            list(window.unchecked_paths),
            list(window.dpuart_upload_paths),
            list(window.dpuart_unchecked_paths),
        )
        try:
            zfile = temp / "z.bin"
            zfile.write_bytes(b"z")
            dfile = temp / "d.bin"
            dfile.write_bytes(b"d")
            dskip = temp / "dskip.bin"
            dskip.write_bytes(b"s")
            d2 = temp / "d2.bin"
            d2.write_bytes(b"dd")
            window.upload_paths = [str(zfile)]
            window.unchecked_paths = []
            window.dpuart_upload_paths = [str(dfile), str(dskip)]
            window.dpuart_unchecked_paths = [str(dskip)]
            window.quick_protocol = "zmodem"
            window.quick_dock.set_protocol("zmodem")
            window.quick_dock.set_files(window.upload_paths, window.unchecked_paths)

            index = window.quick_dock.protocol_combo.findData("dpuart")
            window.quick_dock.protocol_combo.setCurrentIndex(index)
            self.app.processEvents()
            self.assertEqual(window.quick_protocol, "dpuart")
            self.assertEqual(window.quick_dock.current_protocol(), "dpuart")
            self.assertEqual(window.quick_dock.paths, [str(dfile), str(dskip)])
            self.assertEqual(window.quick_dock.unchecked_paths(), [str(dskip)])

            # 在 DPUART 列表里追加文件只影响 DPUART 状态
            window.quick_dock._append_many([str(d2)])
            self.assertEqual(
                window.dpuart_upload_paths, [str(dfile), str(dskip), str(d2)]
            )
            self.assertEqual(window.upload_paths, [str(zfile)])
            self.assertEqual(
                window._load_upload_list("dpuart"),
                [str(dfile), str(dskip), str(d2)],
            )

            index = window.quick_dock.protocol_combo.findData("zmodem")
            window.quick_dock.protocol_combo.setCurrentIndex(index)
            self.app.processEvents()
            self.assertEqual(window.quick_protocol, "zmodem")
            self.assertEqual(window.quick_dock.paths, [str(zfile)])
            self.assertEqual(window.quick_dock.unchecked_paths(), [])
        finally:
            window.quick_protocol = saved[0]
            window.upload_paths = saved[1]
            window.unchecked_paths = saved[2]
            window.dpuart_upload_paths = saved[3]
            window.dpuart_unchecked_paths = saved[4]
            window.quick_dock.set_protocol(saved[0])
            paths, unchecked = window._upload_fields(saved[0])
            window.quick_dock.set_files(paths, unchecked)
            window._save_settings()
            remove_temp_dir(temp)

    def test_poll_serial_auto_detects_dpuart_start(self):
        """空闲终端收到 DPUART START 帧时自动进入 DPUART 接收，不打印乱码。"""
        window = self.window
        wire = encode_frame(
            F_START, 0x1357, seq=512, value=4,
            payload=b"a.bin\0" + b"0" * 64,
        )
        data = b"hello" + wire

        class FakeTransport:
            is_open = True
            error = None
            session_active = False

            def take_rx(self):
                return data

        saved_transport = window.transport
        saved_busy = window._busy
        saved_tail = window._sniff_tail
        saved_auto = window.options.get("auto_receive")
        saved_start = window._start_dpuart_receive
        saved_message = window.terminal.append_message
        saved_bytes = window.terminal.append_bytes
        calls = []
        shown = []
        try:
            window.transport = FakeTransport()
            window._busy = False
            window._sniff_tail = b""
            window.options["auto_receive"] = True
            window._start_dpuart_receive = (
                lambda auto=False, prebuffer=b"", directory=None:
                calls.append((auto, prebuffer))
            )
            window.terminal.append_message = lambda *args, **kwargs: None
            window.terminal.append_bytes = lambda data, *args, **kwargs: shown.append(data)
            window._poll_serial()
            self.assertEqual(len(calls), 1)
            auto, prebuffer = calls[0]
            self.assertTrue(auto)
            self.assertEqual(prebuffer, wire)
            self.assertEqual(b"".join(shown), b"hello")
        finally:
            window.transport = saved_transport
            window._busy = saved_busy
            window._sniff_tail = saved_tail
            if saved_auto is not None:
                window.options["auto_receive"] = saved_auto
            window._start_dpuart_receive = saved_start
            window.terminal.append_message = saved_message
            window.terminal.append_bytes = saved_bytes

    def test_quick_send_dispatches_selected_protocol(self):
        temp = make_temp_dir()
        window = self.window
        saved = (
            window.quick_protocol,
            list(window.upload_paths),
            list(window.unchecked_paths),
            list(window.dpuart_upload_paths),
            list(window.dpuart_unchecked_paths),
            dict(window.upload_aliases),
            dict(window.dpuart_aliases),
        )
        names = ("_require_connection", "_start_dpuart", "_start_zmodem_send")
        originals = {name: getattr(window, name) for name in names}
        try:
            zfile = temp / "z.bin"
            zfile.write_bytes(b"z")
            dfile = temp / "d.bin"
            dfile.write_bytes(b"d")
            window.upload_paths = [str(zfile)]
            window.unchecked_paths = []
            window.dpuart_upload_paths = [str(dfile)]
            window.dpuart_unchecked_paths = []
            z_alias = {file_key(str(zfile)): "Z 别名.bin"}
            d_alias = {file_key(str(dfile)): "D 别名.bin"}
            calls = []
            window._require_connection = lambda: True
            window._start_dpuart = lambda paths, **kwargs: calls.append(
                ("dpuart", list(paths), kwargs.get("show_dialog", True),
                 kwargs.get("names"))
            )
            window._start_zmodem_send = lambda paths, command, **kwargs: calls.append(
                ("zmodem", list(paths), kwargs.get("names"))
            )

            window.quick_dock.set_protocol("dpuart")
            window.quick_protocol = "dpuart"
            window.quick_dock.set_files(window.dpuart_upload_paths[:], [], d_alias)
            window._quick_send([str(dfile)])
            self.assertEqual(
                calls[-1], ("dpuart", [str(dfile)], False, d_alias)
            )

            # 行内“发送”同样不弹进度窗口，并携带别名
            window._quick_send_file(str(dfile))
            self.assertEqual(
                calls[-1], ("dpuart", [str(dfile)], False, d_alias)
            )

            window.quick_dock.set_protocol("zmodem")
            window.quick_protocol = "zmodem"
            window.quick_dock.set_files(window.upload_paths[:], [], z_alias)
            window._quick_send([str(zfile)])
            self.assertEqual(
                calls[-1], ("zmodem", [str(zfile)], z_alias)
            )
        finally:
            for name, func in originals.items():
                setattr(window, name, func)
            window.quick_protocol = saved[0]
            window.upload_paths = saved[1]
            window.unchecked_paths = saved[2]
            window.dpuart_upload_paths = saved[3]
            window.dpuart_unchecked_paths = saved[4]
            window.upload_aliases = saved[5]
            window.dpuart_aliases = saved[6]
            window.quick_dock.set_protocol(saved[0])
            paths, unchecked = window._upload_fields(saved[0])
            window.quick_dock.set_files(
                paths, unchecked, window._alias_fields(saved[0])
            )
            window._save_settings()
            remove_temp_dir(temp)

    def test_upload_dialog_start_flag(self):
        """点“开始上传”才置 start_transfer，取消则两者都不生效。"""
        temp = make_temp_dir()
        try:
            first = temp / "a.bin"
            first.write_bytes(b"x" * 10)
            dialog = ZmodemUploadDialog([str(first)], "")
            dialog._start()
            self.assertTrue(dialog.start_transfer)
            self.assertEqual(dialog.selected, [str(first)])

            cancelled = ZmodemUploadDialog([str(first)], "")
            cancelled.reject()
            self.assertFalse(cancelled.start_transfer)
            self.assertEqual(cancelled.selected, [])
        finally:
            remove_temp_dir(temp)

    def test_unchecked_state_survives_restart(self):
        """勾选状态写进配置文件，重启后读得回来。"""
        temp = make_temp_dir()
        try:
            keep = temp / "keep.bin"
            keep.write_bytes(b"k" * 10)
            skip = temp / "skip.bin"
            skip.write_bytes(b"s" * 10)
            window = self.window
            original = window.unchecked_paths
            try:
                window._remember_unchecked([str(skip)])
                window._save_settings()
                self.assertEqual(window._load_unchecked(), [str(skip)])

                # 文件被删掉后不再记录，避免配置里残留无效路径
                skip.unlink()
                self.assertEqual(window._load_unchecked(), [])
            finally:
                window._remember_unchecked(original)
                window._save_settings()
            self.assertTrue(keep.is_file())
        finally:
            remove_temp_dir(temp)

    def test_start_upload_skips_unchecked(self):
        """菜单里的“启动 Zmodem 上传”也遵守 upload 列表的勾选状态。"""
        temp = make_temp_dir()
        try:
            first = temp / "a.bin"
            first.write_bytes(b"a")
            second = temp / "b.bin"
            second.write_bytes(b"b")
            window = self.window
            saved_paths = window.upload_paths
            saved_unchecked = window.unchecked_paths
            try:
                window.upload_paths = [str(first), str(second)]
                window.unchecked_paths = [str(second)]
                self.assertEqual(window._checked_upload_paths(), [str(first)])
                window.unchecked_paths = [str(first)]
                self.assertEqual(window._checked_upload_paths(), [str(second)])
                window.unchecked_paths = []
                self.assertEqual(window._checked_upload_paths(), [str(first), str(second)])
            finally:
                window.upload_paths = saved_paths
                window.unchecked_paths = saved_unchecked
        finally:
            remove_temp_dir(temp)

    def test_start_zmodem_upload_passes_alias_names(self):
        """菜单“启动 Zmodem 上传”只发送勾选项，并携带对应别名。"""
        temp = make_temp_dir()
        window = self.window
        saved = (
            list(window.upload_paths),
            list(window.unchecked_paths),
            dict(window.upload_aliases),
        )
        original_require = window._require_connection
        original_start = window._start_zmodem_send
        try:
            first = temp / "first.bin"
            first.write_bytes(b"a")
            second = temp / "second.bin"
            second.write_bytes(b"b")
            window.upload_paths = [str(first), str(second)]
            window.unchecked_paths = [str(second)]
            window.upload_aliases = {
                file_key(str(first)): "Z 列表别名.bin",
                file_key(str(second)): "不该发送.bin",
            }
            calls = []
            window._require_connection = lambda: True
            window._start_zmodem_send = (
                lambda paths, command, **kwargs: calls.append(
                    (list(paths), kwargs.get("names"))
                )
            )
            window._start_zmodem_upload()
            self.assertEqual(
                calls,
                [([str(first)],
                  {file_key(str(first)): "Z 列表别名.bin"})],
            )
        finally:
            window._require_connection = original_require
            window._start_zmodem_send = original_start
            window.upload_paths = saved[0]
            window.unchecked_paths = saved[1]
            window.upload_aliases = saved[2]
            window._save_settings()
            remove_temp_dir(temp)

    def test_quick_send_dock(self):
        """面板能勾选、移除、清空，并把状态通过信号交出去。"""
        temp = make_temp_dir()
        try:
            first = temp / "a.bin"
            first.write_bytes(b"a" * 100)
            second = temp / "b.bin"
            second.write_bytes(b"b" * 200)
            dock = QuickSendDock()
            states: list[tuple[list, list]] = []
            sends: list[list] = []
            dock.state_changed.connect(lambda p, u: states.append((list(p), list(u))))
            dock.send_requested.connect(lambda p: sends.append(list(p)))

            dock.set_files([str(first), str(second)], [str(second)])
            self.assertEqual(dock.paths, [str(first), str(second)])
            self.assertEqual(dock.checked_paths(), [str(first)])
            self.assertIn("已勾选 1 个", dock.total_label.text())
            self.assertFalse(states, "加载列表不应误触状态变化")

            dock.start_button.click()
            self.assertEqual(sends[-1], [str(first)])

            dock.list_widget.topLevelItem(1).setCheckState(0, Qt.CheckState.Checked)
            self.assertEqual(states[-1][1], [])
            self.assertIn("共 2 个文件", dock.total_label.text())

            dock.list_widget.setCurrentItem(dock.list_widget.topLevelItem(0))
            dock._remove_selected()
            self.assertEqual(dock.paths, [str(second)])
            self.assertEqual(states[-1][0], [str(second)])

            dock._clear()
            self.assertEqual(dock.paths, [])
            self.assertEqual(states[-1][0], [])
            self.assertFalse(dock.start_button.isEnabled())
            self.assertIn("列表为空", dock.total_label.text())

            # 把文件拖到面板上也能加入列表
            mime = QMimeData()
            mime.setUrls([QUrl.fromLocalFile(str(second))])
            drop = QDropEvent(QPointF(10, 10), Qt.DropAction.CopyAction, mime,
                              Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
            dock.dropEvent(drop)
            self.assertEqual(dock.paths, [str(second)])
            self.assertTrue(drop.isAccepted())
            dock.close()
        finally:
            remove_temp_dir(temp)

    def test_quick_send_selected_row_has_dark_text(self):
        """选中行必须显式指定深色文字，否则无状态文件名会变成白字看不清。"""
        self.assertRegex(
            APP_QSS,
            r"QTreeWidget#quickSendList::item:selected\s*\{[^}]*"
            r"\bcolor\s*:\s*#111827",
        )

    def test_quick_send_aliases_distinguish_same_name(self):
        """同名文件可以起不同别名，按钮和双击都能编辑，删除文件会清别名。"""
        temp = make_temp_dir()
        try:
            dir_a = temp / "a"
            dir_b = temp / "b"
            dir_a.mkdir()
            dir_b.mkdir()
            first = dir_a / "same.bin"
            second = dir_b / "same.bin"
            first.write_bytes(b"a" * 100)
            second.write_bytes(b"b" * 200)

            dock = QuickSendDock()
            states: list[tuple[list, list]] = []
            dock.state_changed.connect(
                lambda p, u: states.append((list(p), list(u)))
            )
            dock.set_protocol("dpuart")
            dock.set_files(
                [str(first), str(second)], [],
                {str(first): "固件A"},
            )
            item_a = dock.list_widget.topLevelItem(0)
            item_b = dock.list_widget.topLevelItem(1)
            self.assertEqual(dock.alias_for(str(first)), "固件A")
            self.assertEqual(dock.alias_for(str(second)), "")
            self.assertIn("固件A", item_a.text(0))
            self.assertIn("same.bin", item_a.text(0))
            self.assertIn("same.bin", item_b.text(0))
            self.assertFalse(dock.alias_button.isEnabled())
            # 别名是接收端文件名：不能与其他文件的接收名重复，也不能含路径分隔符
            self.assertTrue(
                alias_error(
                    str(first), "same.bin",
                    [str(first), str(second)], {},
                )
            )
            self.assertTrue(
                alias_error(
                    str(first), "a/b.bin",
                    [str(first), str(second)], {},
                )
            )
            self.assertEqual(
                alias_error(
                    str(first), "新名字.bin",
                    [str(first), str(second)], {},
                ),
                "",
            )

            dock.list_widget.setCurrentItem(item_b)
            self.assertTrue(dock.alias_button.isEnabled())
            # 先输入已有别名应被拒绝，再输入新别名才生效
            with mock.patch.object(
                QInputDialog, "getText",
                side_effect=[("固件A", True), ("固件B", True)],
            ) as getter, mock.patch.object(
                QMessageBox, "warning", return_value=QMessageBox.StandardButton.Ok
            ) as warning:
                dock.alias_button.click()
            self.assertEqual(getter.call_count, 2)
            self.assertEqual(warning.call_count, 1)
            self.assertEqual(dock.alias_for(str(second)), "固件B")
            self.assertIn("固件B", item_b.text(0))
            self.assertEqual(states[-1][0], [str(first), str(second)])

            # 双击文件名也可以编辑；留空会清除别名
            dock.list_widget.setCurrentItem(item_a)
            with mock.patch.object(
                QInputDialog, "getText", return_value=("", True)
            ):
                dock.list_widget.itemDoubleClicked.emit(item_a, 0)
            self.assertEqual(dock.alias_for(str(first)), "")
            self.assertNotIn("固件A", item_a.text(0))
            self.assertEqual(
                dock.checked_paths(), [str(first), str(second)],
                "别名不应改变实际发送路径",
            )

            # 双击按钮列不应弹出别名编辑
            with mock.patch.object(
                QInputDialog, "getText",
                side_effect=AssertionError("按钮列不应触发别名编辑"),
            ):
                dock.list_widget.itemDoubleClicked.emit(item_b, 1)

            # 移除/清空后别名一起清理
            dock.list_widget.setCurrentItem(item_b)
            dock._remove_selected()
            self.assertEqual(dock.alias_for(str(second)), "")
            dock._clear()
            self.assertEqual(dock.alias_map(), {})
            dock.close()
        finally:
            remove_temp_dir(temp)

    def test_quick_send_aliases_persist(self):
        """别名随列表保存，切换协议后仍能区分同名文件。"""
        temp = make_temp_dir()
        window = self.window
        saved = (
            window.quick_protocol,
            list(window.upload_paths),
            list(window.unchecked_paths),
            dict(window.upload_aliases),
            list(window.dpuart_upload_paths),
            list(window.dpuart_unchecked_paths),
            dict(window.dpuart_aliases),
        )
        try:
            dir_a = temp / "a"
            dir_b = temp / "b"
            dir_a.mkdir()
            dir_b.mkdir()
            first = dir_a / "same.bin"
            second = dir_b / "same.bin"
            first.write_bytes(b"a" * 10)
            second.write_bytes(b"b" * 20)
            window.quick_protocol = "zmodem"
            window.upload_paths = [str(first), str(second)]
            window.unchecked_paths = []
            window.upload_aliases = {}
            window.quick_dock.set_protocol("zmodem")
            window.quick_dock.set_files(window.upload_paths, [], {})

            for row, alias in ((0, "同名A"), (1, "同名B")):
                window.quick_dock.list_widget.setCurrentItem(
                    window.quick_dock.list_widget.topLevelItem(row)
                )
                with mock.patch.object(
                    QInputDialog, "getText", return_value=(alias, True)
                ):
                    window.quick_dock.alias_button.click()

            self.assertEqual(
                window.upload_aliases.get(file_key(str(first))), "同名A"
            )
            self.assertEqual(
                window.upload_aliases.get(file_key(str(second))), "同名B"
            )
            self.assertEqual(
                window._load_aliases("zmodem").get(file_key(str(first))),
                "同名A",
            )
            # 切换到 DPUART 再切回 ZMODEM，别名跟随各自列表恢复
            window._quick_protocol_changed("dpuart")
            window._quick_protocol_changed("zmodem")
            self.assertEqual(window.quick_dock.alias_for(str(first)), "同名A")
            self.assertEqual(window.quick_dock.alias_for(str(second)), "同名B")
            texts = [
                window.quick_dock.list_widget.topLevelItem(row).text(0)
                for row in range(window.quick_dock.list_widget.topLevelItemCount())
            ]
            self.assertTrue(any("同名A" in text for text in texts))
            self.assertTrue(any("同名B" in text for text in texts))
        finally:
            window.quick_protocol = saved[0]
            window.upload_paths = saved[1]
            window.unchecked_paths = saved[2]
            window.upload_aliases = saved[3]
            window.dpuart_upload_paths = saved[4]
            window.dpuart_unchecked_paths = saved[5]
            window.dpuart_aliases = saved[6]
            window.quick_dock.set_protocol(saved[0])
            paths, unchecked = window._upload_fields(saved[0])
            window.quick_dock.set_files(
                paths, unchecked, window._alias_fields(saved[0])
            )
            window._save_settings()
            remove_temp_dir(temp)

    def test_quick_send_dock_in_window(self):
        """主窗口自带面板，改动会立刻落盘，并与上传列表共用同一份数据。"""
        temp = make_temp_dir()
        try:
            first = temp / "a.bin"
            first.write_bytes(b"a" * 10)
            second = temp / "b.bin"
            second.write_bytes(b"b" * 10)
            window = self.window
            saved = (
                window.quick_protocol,
                list(window.upload_paths),
                list(window.unchecked_paths),
                list(window.dpuart_upload_paths),
                list(window.dpuart_unchecked_paths),
            )
            try:
                window.quick_protocol = "zmodem"
                window.quick_dock.set_protocol("zmodem")
                self.assertTrue(window.act_quick_send.isCheckable())
                window._quick_state_changed([str(first), str(second)], [str(second)])
                self.assertEqual(window.upload_paths, [str(first), str(second)])
                self.assertEqual(window.unchecked_paths, [str(second)])
                self.assertEqual(window._load_upload_list(), [str(first), str(second)])
                self.assertEqual(window._load_unchecked(), [str(second)])
                # 面板与对话框共用同一份列表
                window.quick_dock.set_files(window.upload_paths, window.unchecked_paths)
                self.assertEqual(window.quick_dock.checked_paths(), [str(first)])

                window.quick_dock.setVisible(True)
                window.act_quick_send.setChecked(True)
                window.act_quick_send.trigger()
                self.assertFalse(window.quick_dock.isVisible())
                window.quick_dock.setVisible(True)
                self.assertTrue(window.act_quick_send.isChecked())
            finally:
                window.quick_protocol = saved[0]
                window.upload_paths = saved[1]
                window.unchecked_paths = saved[2]
                window.dpuart_upload_paths = saved[3]
                window.dpuart_unchecked_paths = saved[4]
                window.quick_dock.set_protocol(saved[0])
                paths, unchecked = window._upload_fields(saved[0])
                window.quick_dock.set_files(paths, unchecked)
                window._save_settings()
        finally:
            remove_temp_dir(temp)

    def test_quick_send_row_actions(self):
        """DPUART 列表的每行有发送/暂停/继续按钮，状态和信号能联动。"""
        temp = make_temp_dir()
        try:
            first = temp / "a.bin"
            first.write_bytes(b"a" * 100)
            second = temp / "b.bin"
            second.write_bytes(b"b" * 200)
            third = temp / "c.bin"
            third.write_bytes(b"c" * 300)
            dock = QuickSendDock()
            dock.set_protocol("dpuart")
            dock.set_files([str(first), str(second), str(third)], [])
            dock.set_job_states({
                file_key(str(first)): {
                    "state": "active", "error": "", "total": 100,
                    "transferred": 50,
                },
                file_key(str(second)): {
                    "state": "paused", "error": "", "total": 200,
                    "transferred": 50,
                },
            })
            dock.set_runtime_state(True, True, True)

            self.assertFalse(dock.list_widget.isColumnHidden(1))
            self.assertIn("发送中 1", dock.total_label.text())
            self.assertIn("已暂停 1", dock.total_label.text())
            self.assertFalse(dock.stop_button.isHidden())
            self.assertTrue(dock.stop_button.isEnabled())
            self.assertFalse(dock.pause_all_button.isHidden())
            self.assertTrue(dock.pause_all_button.isEnabled())
            self.assertEqual(dock.pause_all_button.text(), "全部暂停")
            row_a = dock._row_actions[file_key(str(first))]
            row_b = dock._row_actions[file_key(str(second))]
            row_c = dock._row_actions[file_key(str(third))]
            self.assertFalse(row_a.send_button.isEnabled())
            self.assertTrue(row_a.pause_button.isEnabled())
            self.assertEqual(row_a.pause_button.text(), "暂停")
            self.assertFalse(row_b.send_button.isEnabled())
            self.assertTrue(row_b.pause_button.isEnabled())
            self.assertEqual(row_b.pause_button.text(), "继续")
            # 列表行内的进度条数据
            self.assertEqual(dock.progress_percent(str(first)), 50)
            self.assertEqual(dock.progress_percent(str(second)), 25)
            self.assertEqual(
                dock.list_widget.topLevelItem(0).data(0, _PROGRESS_ROLE), 500
            )
            # 不在队列里的文件可以单独点击发送
            self.assertTrue(row_c.send_button.isEnabled())
            self.assertFalse(row_c.pause_button.isEnabled())

            stops = []
            pause_alls = []
            pauses = []
            resumes = []
            dock.stop_requested.connect(lambda: stops.append(True))
            dock.pause_all_requested.connect(lambda: pause_alls.append(True))
            dock.file_pause_requested.connect(pauses.append)
            dock.file_resume_requested.connect(resumes.append)
            dock.stop_button.click()
            dock.pause_all_button.click()
            row_a.pause_button.click()
            row_b.pause_button.click()
            self.assertEqual(stops, [True])
            self.assertEqual(pause_alls, [True])
            self.assertEqual(pauses, [str(first)])
            self.assertEqual(resumes, [str(second)])

            dock.set_dpuart_paused(True)
            self.assertEqual(dock.pause_all_button.text(), "全部继续")
            dock.set_dpuart_paused(False)
            self.assertEqual(dock.pause_all_button.text(), "全部暂停")
            # 进度窗口存在时，整批控制由窗口负责，列表底栏不重复显示
            dock.set_dialog_open(True)
            self.assertTrue(dock.pause_all_button.isHidden())
            self.assertTrue(dock.stop_button.isHidden())
            dock.set_dialog_open(False)
            self.assertFalse(dock.pause_all_button.isHidden())

            # 仅有进度变化、状态不变时也要刷新进度条
            dock.set_job_states({
                file_key(str(first)): {
                    "state": "active", "error": "", "total": 100,
                    "transferred": 75,
                },
                file_key(str(second)): {
                    "state": "paused", "error": "", "total": 200,
                    "transferred": 50,
                },
            })
            self.assertEqual(dock.progress_percent(str(first)), 75)
            self.assertEqual(
                dock.list_widget.topLevelItem(0).data(0, _PROGRESS_ROLE), 750
            )

            # 批次结束后，完成状态保留；该行“发送”可重新发起
            dock.set_runtime_state(True, False, False)
            dock.set_job_states({
                file_key(str(first)): {
                    "state": "done", "error": "", "total": 100,
                    "transferred": 100,
                },
            })
            self.assertTrue(dock.stop_button.isHidden())
            self.assertTrue(dock.pause_all_button.isHidden())
            self.assertTrue(row_a.send_button.isEnabled())
            self.assertEqual(dock.progress_percent(str(first)), 100)
            self.assertIn("已完成 1", dock.total_label.text())

            dock.set_protocol("zmodem")
            self.assertTrue(dock.list_widget.isColumnHidden(1))
            dock.close()
        finally:
            remove_temp_dir(temp)

    def test_quick_send_file_while_dpuart_manager_active(self):
        """发送器正在跑时，行内“发送”走追加队列而不是被“已有传输”拦住。"""
        temp = make_temp_dir()
        window = self.window
        saved = (
            window.quick_protocol,
            list(window.upload_paths),
            list(window.unchecked_paths),
            list(window.dpuart_upload_paths),
            list(window.dpuart_unchecked_paths),
            window.transport,
        )
        original_manager = window._current_dpuart_manager
        original_start = window._start_dpuart
        try:
            path = temp / "row.bin"
            path.write_bytes(b"x" * 10)

            class FakeManager:
                def __init__(self):
                    self.enqueued = []
                    self.names = []

                def enqueue_files(self, paths, names=None):
                    self.enqueued.extend(paths)
                    self.names.append(dict(names or {}))
                    return len(paths)

                def job_states(self):
                    return {}

            manager = FakeManager()
            window.transport = type("FakeTransport", (), {"is_open": True})()
            window._current_dpuart_manager = lambda: manager
            starts = []
            window._start_dpuart = lambda paths, **kwargs: starts.append(paths)
            window.quick_protocol = "dpuart"
            window.quick_dock.set_protocol("dpuart")
            row_alias = {file_key(str(path)): "行别名.bin"}
            window.quick_dock.set_files([str(path)], [], row_alias)
            window.quick_dock.set_runtime_state(True, True, True)

            window._quick_send_file(str(path))
            window._quick_send([str(path)])
            self.assertEqual(manager.enqueued, [str(path), str(path)])
            self.assertEqual(manager.names, [row_alias, row_alias])
            self.assertEqual(starts, [])
        finally:
            window._current_dpuart_manager = original_manager
            window._start_dpuart = original_start
            window.transport = saved[5]
            window.quick_protocol = saved[0]
            window.upload_paths = saved[1]
            window.unchecked_paths = saved[2]
            window.dpuart_upload_paths = saved[3]
            window.dpuart_unchecked_paths = saved[4]
            window.quick_dock.set_protocol(saved[0])
            paths, unchecked = window._upload_fields(saved[0])
            window.quick_dock.set_files(paths, unchecked)
            window._save_settings()
            window._update_actions()
            remove_temp_dir(temp)

    def test_start_dpuart_uses_batch_sender(self):
        """DPUART 上传入口应创建多文件会话队列发送器。"""
        temp = make_temp_dir()
        window = self.window
        original_start = window._start_session
        try:
            first = temp / "one.bin"
            first.write_bytes(b"1")
            second = temp / "two.bin"
            second.write_bytes(b"2")
            captured = []
            window._start_session = (
                lambda session, title, **kwargs: captured.append(session)
            )
            window._start_dpuart([str(first), str(second)])
            self.assertEqual(len(captured), 1)
            self.assertIsInstance(captured[0], DpuartBatchSender)
            self.assertEqual(
                set(captured[0].job_states()),
                {file_key(str(first)), file_key(str(second))},
            )
        finally:
            window._start_session = original_start
            remove_temp_dir(temp)

    def test_list_upload_does_not_show_progress_dialog(self):
        """列表上传（show_dialog=False）不创建 TransferDialog。"""

        class Dummy(TransferSession):
            def run(self):
                return TransferResult([], 0, "完成")

        window = self.window
        worker = mock.MagicMock()
        transport = type("FakeTransport", (), {
            "is_open": True,
            "begin_session": lambda self, prebuffer=b"": None,
            "end_session": lambda self: None,
        })()
        saved = (
            window.worker, window._busy, window.transport,
            window.transfer_dialog, window._session_count,
            window.status_hint.text(),
        )
        try:
            with (
                mock.patch(
                    "serialtransfer.ui.main_window.TransferWorker",
                    return_value=worker,
                ),
                mock.patch(
                    "serialtransfer.ui.main_window.TransferDialog"
                ) as dialog_cls,
                mock.patch.object(window, "_update_actions"),
            ):
                window.transport = transport
                window.worker = None
                window._busy = False
                window.transfer_dialog = None
                window._start_session(
                    Dummy(None), "DPUART 发送", show_dialog=False
                )
                dialog_cls.assert_not_called()
                worker.start.assert_called_once()
        finally:
            window.worker = saved[0]
            window._busy = saved[1]
            window.transport = saved[2]
            window.transfer_dialog = saved[3]
            window._session_count = saved[4]
            window.status_hint.setText(saved[5])

    def test_start_dpuart_upload_uses_list_without_dialog(self):
        """菜单“启动 DPUART 上传”按列表上传处理，切到 DPUART 列表且不弹窗。"""
        temp = make_temp_dir()
        window = self.window
        saved = (
            window.quick_protocol,
            list(window.upload_paths),
            list(window.unchecked_paths),
            list(window.dpuart_upload_paths),
            list(window.dpuart_unchecked_paths),
            window.quick_dock.isVisible(),
            dict(window.dpuart_aliases),
        )
        original_require = window._require_connection
        original_start = window._start_dpuart
        try:
            path = temp / "menu_list.bin"
            path.write_bytes(b"x" * 10)
            window.dpuart_upload_paths = [str(path)]
            window.dpuart_unchecked_paths = []
            window.dpuart_aliases = {file_key(str(path)): "菜单别名.bin"}
            window.quick_protocol = "zmodem"
            window.quick_dock.set_protocol("zmodem")
            calls = []
            window._require_connection = lambda: True
            window._start_dpuart = (
                lambda paths, show_dialog=True, **kwargs: calls.append(
                    (list(paths), show_dialog, kwargs.get("names"))
                )
            )
            window._start_dpuart_upload()
            self.assertEqual(
                calls,
                [([str(path)], False,
                  {file_key(str(path)): "菜单别名.bin"})],
            )
            self.assertEqual(window.quick_dock.current_protocol(), "dpuart")
        finally:
            window._require_connection = original_require
            window._start_dpuart = original_start
            window.quick_protocol = saved[0]
            window.upload_paths = saved[1]
            window.unchecked_paths = saved[2]
            window.dpuart_upload_paths = saved[3]
            window.dpuart_unchecked_paths = saved[4]
            window.dpuart_aliases = saved[6]
            window.quick_dock.set_protocol(saved[0])
            paths, unchecked = window._upload_fields(saved[0])
            window.quick_dock.set_files(
                paths, unchecked, window._alias_fields(saved[0])
            )
            window.quick_dock.setVisible(saved[5])
            window._save_settings()
            remove_temp_dir(temp)

    def test_options(self):
        dialog = OptionsDialog({"download_dir": str(BASE), "auto_receive": True})
        values = dialog.values()
        self.assertEqual(values["encoding"], "utf-8")
        self.assertTrue(values["auto_receive"])
        self.assertIn("download_dir", values)
        self.assertIn("overwrite", values)
        self.assertEqual(values.get("dpuart_packet_size"), 4096)

        tabs = dialog.findChild(QTabWidget)
        titles = [tabs.tabText(i) for i in range(tabs.count())]
        self.assertIn("接收", titles)
        self.assertIn("ZMODEM", titles)
        self.assertIn("DPUART", titles)
        dialog.dpuart_packet_size.setCurrentIndex(
            dialog.dpuart_packet_size.findData(8192)
        )
        self.assertEqual(dialog.values()["dpuart_packet_size"], 8192)
        dialog.close()

    def test_receive_dir_is_shared_by_all_protocols(self):
        """默认接收目录对所有接收协议生效，并会在需要时自动创建。"""
        temp = make_temp_dir()
        original = self.window.options.get("download_dir")
        try:
            target = temp / "inbox"
            self.window.options["download_dir"] = str(target)
            self.assertEqual(self.window._receive_dir(), os.path.normpath(str(target)))
            self.assertTrue(target.is_dir())

            for cls in (KermitReceiver, YmodemReceiver, ZmodemReceiver, DpuartReceiver):
                self.assertTrue(cls.destination_mutable, cls.__name__)

            first = temp / "first"
            second = temp / "second"
            first.mkdir()
            second.mkdir()
            receiver = YmodemReceiver(None, str(first))
            self.assertEqual(Path(receiver._destination("a.bin", 4)).parent, first)
            receiver.set_destination(str(second))
            self.assertEqual(receiver.directory, os.path.abspath(str(second)))
            self.assertEqual(Path(receiver._destination("b.bin", 4)).parent, second)
        finally:
            self.window.options["download_dir"] = original
            remove_temp_dir(temp)

    def test_protocol_choose_dialog(self):
        temp = make_temp_dir()
        try:
            first = temp / "a.bin"
            first.write_bytes(b"x" * 10)
            second = temp / "b.txt"
            second.write_bytes(b"y" * 20)

            multi = ProtocolChooseDialog([str(first), str(second)])
            self.assertEqual(multi.protocol_combo.currentData(), "zmodem")
            model = multi.protocol_combo.model()
            xmodem_row = multi.protocol_combo.findData("xmodem")
            self.assertFalse(model.item(xmodem_row).isEnabled())
            self.assertTrue(model.item(multi.protocol_combo.findData("dpuart")).isEnabled())
            self.assertTrue(model.item(multi.protocol_combo.findData("ymodem")).isEnabled())
            self.assertEqual(multi.file_list.count(), 2)

            single = ProtocolChooseDialog([str(first)])
            self.assertTrue(single.protocol_combo.model()
                            .item(single.protocol_combo.findData("xmodem")).isEnabled())
            self.assertTrue(single.protocol_combo.model()
                            .item(single.protocol_combo.findData("dpuart")).isEnabled())
            single.protocol_combo.setCurrentIndex(
                single.protocol_combo.findData("xmodem")
            )
            self.assertFalse(single.command_edit.isEnabled())
            single.protocol_combo.setCurrentIndex(
                single.protocol_combo.findData("zmodem")
            )
            self.assertTrue(single.command_edit.isEnabled())
            single._start()
            self.assertEqual(single.protocol, "zmodem")
            multi.close()
            single.close()
        finally:
            remove_temp_dir(temp)

    def test_dropped_files_added_to_quick_list(self):
        """拖入主窗口的文件直接进入当前协议的快速发送列表，不自动发送。"""
        temp = make_temp_dir()
        window = self.window
        saved = (
            window.quick_protocol,
            list(window.upload_paths),
            list(window.unchecked_paths),
            list(window.dpuart_upload_paths),
            list(window.dpuart_unchecked_paths),
            window.quick_dock.isVisible(),
        )
        names = ("_start_zmodem_send", "_start_dpuart", "_require_connection")
        originals = {name: getattr(window, name) for name in names}
        try:
            path = temp / "drop.bin"
            path.write_bytes(b"1")
            folder = temp / "folder"
            folder.mkdir()
            mime = QMimeData()
            mime.setUrls([QUrl.fromLocalFile(str(path))])
            files = MainWindow._dropped_local_files(mime)
            self.assertEqual(files, [str(path)])

            calls = []
            for name in names:
                setattr(window, name,
                        lambda *args, _name=name, **kwargs: calls.append(_name))
            window.quick_protocol = "zmodem"
            window.quick_dock.set_protocol("zmodem")
            window.upload_paths = []
            window.quick_dock.set_files([], [])
            window.quick_dock.setVisible(False)
            self.assertFalse(window.transport.is_open)

            with mock.patch.object(
                ProtocolChooseDialog, "exec",
                side_effect=AssertionError("拖放不应弹出协议选择框"),
            ):
                window._handle_dropped_files([str(path), str(folder)])

            self.assertEqual(window.upload_paths, [str(path)])
            self.assertEqual(window.quick_dock.paths, [str(path)])
            self.assertFalse(window.quick_dock.isHidden())
            self.assertFalse(window._busy)
            self.assertFalse(calls, "拖放只加入列表，不应自动开始发送")

            # 当前列表切到 DPUART 时，拖入文件进入 DPUART 列表。
            window.quick_dock.set_protocol("dpuart")
            window.dpuart_upload_paths = []
            window.quick_dock.set_files([], [])
            second = temp / "drop2.bin"
            second.write_bytes(b"2")
            window._handle_dropped_files([str(second)])
            self.assertEqual(window.dpuart_upload_paths, [str(second)])
            # 重复拖入不会产生重复项。
            window._handle_dropped_files([str(second)])
            self.assertEqual(window.dpuart_upload_paths, [str(second)])
            self.assertFalse(calls)
            self.assertIn("已添加", window.terminal.toPlainText())
        finally:
            for name, func in originals.items():
                setattr(window, name, func)
            window.quick_protocol = saved[0]
            window.upload_paths = saved[1]
            window.unchecked_paths = saved[2]
            window.dpuart_upload_paths = saved[3]
            window.dpuart_unchecked_paths = saved[4]
            window.quick_dock.set_protocol(saved[0])
            paths, unchecked = window._upload_fields(saved[0])
            window.quick_dock.set_files(paths, unchecked)
            window.quick_dock.setVisible(saved[5])
            window._save_settings()
            remove_temp_dir(temp)

    def test_terminal_ignores_drops(self):
        """终端不接收拖放，事件交给主窗口加入快速发送列表。"""
        self.assertFalse(self.window.terminal.acceptDrops())
        self.assertFalse(self.window.terminal.viewport().acceptDrops())
        self.assertTrue(self.window.acceptDrops())

    def test_remote_cancel_resets_send_state(self):
        """接收端取消后，界面要退出忙碌并允许马上重新发送。"""
        temp = make_temp_dir()
        window = self.window
        saved = (
            window.quick_protocol,
            list(window.dpuart_upload_paths),
            list(window.dpuart_unchecked_paths),
            window._dpuart_last_states,
            window.quick_dock.isVisible(),
        )
        transport = window.transport
        worker = window.worker
        busy = window._busy
        try:
            path = temp / "remote_cancel.bin"
            path.write_bytes(b"x" * 1024)
            key = file_key(str(path))

            class FakeManager(DpuartBatchSender):
                remote_cancelled = True

                def __init__(self):
                    pass

                def job_states(self):
                    return {
                        key: {
                            "path": str(path), "state": "cancelled",
                            "error": "", "transferred": 0, "total": 1024,
                            "order": 0,
                        }
                    }

            class FakeTransport:
                is_open = True
                config = None
                error = ""
                rx_bytes = 0
                tx_bytes = 0

                def end_session(self):
                    pass

                def take_rx(self):
                    return b""

            class FakeWorker:
                session = FakeManager()

            window.dpuart_upload_paths = [str(path)]
            window.dpuart_unchecked_paths = []
            window._dpuart_last_states = {}
            window.quick_protocol = "dpuart"
            window.quick_dock.set_protocol("dpuart")
            window.quick_dock.set_files([str(path)], [])
            window.quick_dock.setVisible(True)
            window.transport = FakeTransport()
            window.worker = FakeWorker()
            window._busy = True
            window._update_actions()

            window._on_session_cancelled()
            window._on_worker_finished()

            self.assertFalse(window._busy)
            self.assertIsNone(window.worker)
            self.assertIn("接收端已取消传输", window.terminal.toPlainText())
            self.assertEqual(window.quick_dock.job_state(str(path)), "cancelled")
            # 批次已结束且界面不再忙碌，该文件可以立即重新发送。
            row = window.quick_dock._row_actions[key]
            self.assertTrue(row.send_button.isEnabled())
            self.assertFalse(window.quick_dock.pause_all_button.isVisible())
        finally:
            window.transport = transport
            window.worker = worker
            window._busy = busy
            window.quick_protocol = saved[0]
            window.dpuart_upload_paths = saved[1]
            window.dpuart_unchecked_paths = saved[2]
            window._dpuart_last_states = saved[3]
            window.quick_dock.set_protocol(saved[0])
            paths, unchecked = window._upload_fields(saved[0])
            window.quick_dock.set_files(paths, unchecked)
            window._dpuart_last_states = saved[3]
            window.quick_dock.set_job_states(saved[3])
            window.quick_dock.setVisible(saved[4])
            window._update_actions()
            window._save_settings()
            remove_temp_dir(temp)

    def test_send_files_via_dispatches_protocols(self):
        """按协议分发到对应的发送入口（供非拖放流程复用）。"""
        temp = make_temp_dir()
        names = ("_start_zmodem_send", "_start_ymodem", "_start_xmodem",
                 "_start_kermit", "_start_binary", "_start_ascii",
                 "_start_dpuart")
        originals = {name: getattr(self.window, name) for name in names}
        calls = []
        transport = self.window.transport
        try:
            first = temp / "a.bin"
            first.write_bytes(b"x" * 8)
            second = temp / "b.bin"
            second.write_bytes(b"y" * 8)

            for name in names:
                setattr(self.window, name,
                        lambda *args, _name=name, **kwargs: calls.append((_name, args)))

            self.window.transport = type("FakeTransport", (), {"is_open": True})()
            self.window._busy = False

            self.window._send_files_via("ymodem", [str(first), str(second)])
            self.window._send_files_via("xmodem", [str(first), str(second)])
            self.window._send_files_via("binary", [str(first)])
            self.window._send_files_via("dpuart", [str(first), str(second)])
            self.assertEqual([c[0] for c in calls],
                             ["_start_ymodem", "_start_xmodem", "_start_binary",
                              "_start_dpuart"])
            self.assertEqual(calls[1][1], (str(first),))
            self.assertEqual(calls[3][1], ([str(first), str(second)],))
        finally:
            for name, func in originals.items():
                setattr(self.window, name, func)
            self.window.transport = transport
            self.window._busy = False
            remove_temp_dir(temp)


if __name__ == "__main__":
    unittest.main(verbosity=2)
