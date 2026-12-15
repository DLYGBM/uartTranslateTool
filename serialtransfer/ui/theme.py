"""界面主题。"""

from __future__ import annotations

APP_QSS = """
* {
    font-family: "Microsoft YaHei UI", "Segoe UI", sans-serif;
    font-size: 9pt;
}
QWidget {
    color: #1F2937;
}
QMainWindow, QDialog {
    background: #F3F4F6;
    color: #1F2937;
}
QLabel {
    color: #1F2937;
    background: transparent;
}
QCheckBox, QRadioButton {
    color: #1F2937;
}
QWidget#connectionBar {
    background: #FFFFFF;
    border-bottom: 1px solid #E5E7EB;
}
QLabel#appTitle {
    font-size: 12pt;
    font-weight: 600;
    color: #111827;
}
QLabel#hint, QLabel#muted {
    color: #6B7280;
}
QLabel#statusStrong {
    color: #111827;
    font-weight: 600;
}
QMenuBar {
    background: #FFFFFF;
    color: #1F2937;
    border-bottom: 1px solid #E5E7EB;
    padding: 2px 6px;
}
QMenuBar::item {
    background: transparent;
    padding: 5px 10px;
    border-radius: 4px;
}
QMenuBar::item:selected {
    background: #E8F0FE;
    color: #1D4ED8;
}
QMenu {
    background: #FFFFFF;
    color: #1F2937;
    border: 1px solid #D1D5DB;
    padding: 4px;
}
QMenu::item {
    padding: 6px 28px 6px 24px;
    border-radius: 4px;
}
QMenu::item:selected {
    background: #E8F0FE;
    color: #1D4ED8;
}
QMenu::item:disabled {
    color: #9CA3AF;
}
QMenu::separator {
    height: 1px;
    background: #E5E7EB;
    margin: 4px 8px;
}
QToolBar {
    background: #FFFFFF;
    border: none;
    border-bottom: 1px solid #E5E7EB;
    spacing: 6px;
    padding: 4px;
}
QStatusBar {
    background: #FFFFFF;
    border-top: 1px solid #E5E7EB;
    color: #4B5563;
}
QStatusBar::item { border: none; }
QPushButton {
    background: #FFFFFF;
    border: 1px solid #D1D5DB;
    border-radius: 4px;
    padding: 5px 14px;
    min-height: 18px;
    color: #1F2937;
}
QPushButton:hover { background: #F9FAFB; border-color: #9CA3AF; }
QPushButton:pressed { background: #F3F4F6; }
QPushButton:disabled { color: #9CA3AF; background: #F9FAFB; border-color: #E5E7EB; }
QPushButton#primary {
    background: #2563EB;
    border-color: #2563EB;
    color: #FFFFFF;
    font-weight: 600;
}
QPushButton#primary:hover { background: #1D4ED8; border-color: #1D4ED8; }
QPushButton#primary:disabled { background: #93C5FD; border-color: #93C5FD; color: #F9FAFB; }
QPushButton#danger { color: #B91C1C; border-color: #FCA5A5; }
QPushButton#danger:hover { background: #FEF2F2; }
QLineEdit, QComboBox, QSpinBox, QDoubleSpinBox {
    background: #FFFFFF;
    color: #111827;
    border: 1px solid #D1D5DB;
    border-radius: 4px;
    padding: 4px 6px;
    min-height: 20px;
    selection-background-color: #BFDBFE;
    selection-color: #111827;
}
QComboBox {
    padding-right: 24px;
}
QComboBox QAbstractItemView {
    background: #FFFFFF;
    color: #111827;
    border: 1px solid #D1D5DB;
    selection-background-color: #E8F0FE;
    selection-color: #1D4ED8;
    outline: none;
}
QLineEdit:focus, QComboBox:focus, QSpinBox:focus, QDoubleSpinBox:focus {
    border-color: #2563EB;
}
QPlainTextEdit#terminal {
    background: #0B0E14;
    color: #D7DEE8;
    border: 1px solid #1F2937;
    border-radius: 6px;
    padding: 8px;
    selection-background-color: #264F78;
    selection-color: #FFFFFF;
}
QListWidget, QTreeWidget#quickSendList {
    background: #FFFFFF;
    color: #111827;
    border: 1px solid #D1D5DB;
    border-radius: 4px;
    padding: 4px;
}
QListWidget::item { padding: 4px 6px; }
QListWidget::item:selected { background: #E8F0FE; color: #1D4ED8; }
QTreeWidget#quickSendList::item { padding: 3px 4px; }
QTreeWidget#quickSendList::item:selected { background: #E8F0FE; color: #111827; }
QPushButton#rowAction {
    padding: 1px 3px;
    min-height: 16px;
    font-size: 8pt;
}
QProgressBar {
    background: #E5E7EB;
    border: none;
    border-radius: 4px;
    height: 16px;
    text-align: center;
    color: #111827;
}
QProgressBar::chunk {
    background: #2563EB;
    border-radius: 4px;
}
QTabWidget::pane {
    border: 1px solid #E5E7EB;
    background: #FFFFFF;
    border-radius: 4px;
}
QTabBar::tab {
    background: transparent;
    padding: 7px 14px;
    color: #4B5563;
}
QTabBar::tab:selected {
    color: #1D4ED8;
    border-bottom: 2px solid #2563EB;
}
QGroupBox {
    border: 1px solid #E5E7EB;
    border-radius: 6px;
    margin-top: 10px;
    padding: 10px 8px 6px 8px;
    background: #FFFFFF;
}
QGroupBox::title {
    subcontrol-origin: margin;
    left: 10px;
    padding: 0 4px;
    color: #374151;
}
QCheckBox { spacing: 6px; }
QScrollBar:vertical {
    background: transparent;
    width: 10px;
    margin: 0;
}
QScrollBar::handle:vertical {
    background: #4B5563;
    min-height: 24px;
    border-radius: 5px;
}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; }
QScrollBar:horizontal {
    background: transparent;
    height: 10px;
}
QScrollBar::handle:horizontal {
    background: #4B5563;
    min-width: 24px;
    border-radius: 5px;
}
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal { width: 0; }
QToolTip {
    background: #111827;
    color: #FFFFFF;
    border: none;
    padding: 5px;
}
"""
