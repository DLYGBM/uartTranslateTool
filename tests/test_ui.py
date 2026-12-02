"""离屏 UI 冒烟测试（不依赖真实串口）。"""

import os
import sys
import unittest
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))
sys.path.insert(0, str(BASE / "libs"))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QPA_FONTDIR", r"C:\Windows\Fonts")
os.environ["SERIALTRANSFER_CONFIG"] = str(BASE / ".tmp" / "ui_test_settings.ini")

from PyQt6.QtCore import Qt
from PyQt6.QtGui import QPalette
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication

from serialtransfer.app import create_application
from serialtransfer.core.serial_transport import MAX_BAUDRATE, MIN_BAUDRATE, SerialConfig
from serialtransfer.ui.dialogs import (
    AsciiSendDialog,
    OptionsDialog,
    SerialSettingsDialog,
    TransferDialog,
    ZmodemUploadDialog,
)
from serialtransfer.ui.terminal import TerminalView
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
            dialog.close()
        finally:
            remove_temp_dir(temp)

    def test_options(self):
        dialog = OptionsDialog({"download_dir": str(BASE), "auto_receive": True})
        values = dialog.values()
        self.assertEqual(values["encoding"], "utf-8")
        self.assertTrue(values["auto_receive"])
        dialog.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
