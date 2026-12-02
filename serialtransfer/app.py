"""应用启动入口。"""

from __future__ import annotations

import ctypes
import os
import sys

from PyQt6.QtCore import Qt, QTimer
from PyQt6.QtGui import QColor, QFont, QPalette
from PyQt6.QtWidgets import QApplication

from . import __app_name__, __version__
from .ui.main_window import MainWindow
from .ui.theme import APP_QSS


def _set_windows_app_id() -> None:
    if sys.platform != "win32":
        return
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(
            f"SerialTransfer.{__version__}"
        )
    except Exception:
        pass


def _light_palette() -> QPalette:
    """固定浅色调色板。

    Windows 深色模式下 Qt 会给出深色 palette，而 QSS 只覆盖了部分背景色，
    结果就是白底窗口上出现白字（下拉框、标签几乎看不见）。这里显式使用
    浅色 palette，保证界面不再受系统主题影响。
    """
    palette = QPalette()
    window = QColor("#F3F4F6")
    text = QColor("#111827")
    palette.setColor(QPalette.ColorRole.Window, window)
    palette.setColor(QPalette.ColorRole.WindowText, text)
    palette.setColor(QPalette.ColorRole.Base, QColor("#FFFFFF"))
    palette.setColor(QPalette.ColorRole.AlternateBase, QColor("#F9FAFB"))
    palette.setColor(QPalette.ColorRole.ToolTipBase, QColor("#111827"))
    palette.setColor(QPalette.ColorRole.ToolTipText, QColor("#FFFFFF"))
    palette.setColor(QPalette.ColorRole.Text, text)
    palette.setColor(QPalette.ColorRole.Button, QColor("#FFFFFF"))
    palette.setColor(QPalette.ColorRole.ButtonText, QColor("#1F2937"))
    palette.setColor(QPalette.ColorRole.BrightText, QColor("#DC2626"))
    palette.setColor(QPalette.ColorRole.Link, QColor("#2563EB"))
    palette.setColor(QPalette.ColorRole.Highlight, QColor("#2563EB"))
    palette.setColor(QPalette.ColorRole.HighlightedText, QColor("#FFFFFF"))
    palette.setColor(QPalette.ColorRole.PlaceholderText, QColor("#9CA3AF"))
    # 3D 边框相关角色也要显式给浅色值，否则复选框、下拉箭头会没有边框。
    palette.setColor(QPalette.ColorRole.Light, QColor("#FFFFFF"))
    palette.setColor(QPalette.ColorRole.Midlight, QColor("#E5E7EB"))
    palette.setColor(QPalette.ColorRole.Mid, QColor("#D1D5DB"))
    palette.setColor(QPalette.ColorRole.Dark, QColor("#9CA3AF"))
    palette.setColor(QPalette.ColorRole.Shadow, QColor("#6B7280"))

    disabled = QPalette.ColorGroup.Disabled
    for role in (
        QPalette.ColorRole.WindowText,
        QPalette.ColorRole.Text,
        QPalette.ColorRole.ButtonText,
    ):
        palette.setColor(disabled, role, QColor("#9CA3AF"))
    palette.setColor(disabled, QPalette.ColorRole.Base, QColor("#F9FAFB"))
    palette.setColor(disabled, QPalette.ColorRole.Button, QColor("#F9FAFB"))
    return palette


def create_application(argv: list[str] | None = None) -> tuple[QApplication, MainWindow]:
    _set_windows_app_id()
    QApplication.setAttribute(Qt.ApplicationAttribute.AA_DontShowIconsInMenus, False)
    app = QApplication(argv if argv is not None else sys.argv)
    app.setApplicationName(__app_name__)
    app.setApplicationDisplayName(__app_name__)
    app.setOrganizationName("SerialTransfer")
    app.setApplicationVersion(__version__)
    app.setStyle("Fusion")
    # setStyle 之后再设置调色板，避免被样式默认 palette 覆盖。
    app.setPalette(_light_palette())
    app.setStyleSheet(APP_QSS)
    font = QFont("Microsoft YaHei UI", 9)
    app.setFont(font)
    window = MainWindow()
    return app, window


def main(argv: list[str] | None = None) -> int:
    app, window = create_application(argv)
    window.show()
    autoclose = os.environ.get("SERIALTRANSFER_AUTOCLOSE_MS")
    if autoclose:
        try:
            QTimer.singleShot(max(100, int(autoclose)), app.quit)
        except ValueError:
            pass
    return app.exec()
