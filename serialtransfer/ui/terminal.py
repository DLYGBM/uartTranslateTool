"""终端控件：显示串口输出、捕获键盘输入、基础 ANSI 处理。"""

from __future__ import annotations

import codecs
import re
from typing import Callable, Optional

from PyQt6.QtCore import Qt, QSize, pyqtSignal
from PyQt6.QtGui import QColor, QFont, QKeyEvent, QTextCharFormat, QTextCursor
from PyQt6.QtWidgets import QApplication, QMenu, QPlainTextEdit


_CSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_OSC_RE = re.compile(r"\x1b\].*?(?:\x07|\x1b\\)", re.S)


def strip_ansi(text: str) -> str:
    return _OSC_RE.sub("", _CSI_RE.sub("", text))


class AnsiStripper:
    """跨数据块丢弃 ANSI 转义序列（避免半截序列显示成乱码）。"""

    def __init__(self) -> None:
        self.state = "normal"

    def feed(self, text: str) -> str:
        out: list[str] = []
        for ch in text:
            if self.state == "normal":
                if ch == "\x1b":
                    self.state = "esc"
                else:
                    out.append(ch)
            elif self.state == "esc":
                if ch == "[":
                    self.state = "csi"
                elif ch == "]":
                    self.state = "osc"
                else:
                    self.state = "normal"
            elif self.state == "csi":
                if "@" <= ch <= "~":
                    self.state = "normal"
            elif self.state == "osc":
                if ch == "\x07":
                    self.state = "normal"
                elif ch == "\x1b":
                    self.state = "osc_esc"
            elif self.state == "osc_esc":
                self.state = "normal" if ch == "\\" else "osc"
        return "".join(out)


class TerminalView(QPlainTextEdit):
    """只读终端；键盘输入通过 ``send`` 信号交给串口。"""

    send = pyqtSignal(bytes)

    KEY_SEQUENCES = {
        Qt.Key.Key_Up: b"\x1b[A",
        Qt.Key.Key_Down: b"\x1b[B",
        Qt.Key.Key_Right: b"\x1b[C",
        Qt.Key.Key_Left: b"\x1b[D",
        Qt.Key.Key_Home: b"\x1b[H",
        Qt.Key.Key_End: b"\x1b[F",
        Qt.Key.Key_Insert: b"\x1b[2~",
        Qt.Key.Key_Delete: b"\x1b[3~",
        Qt.Key.Key_PageUp: b"\x1b[5~",
        Qt.Key.Key_PageDown: b"\x1b[6~",
        Qt.Key.Key_Backspace: b"\x7f",
        Qt.Key.Key_Tab: b"\t",
        Qt.Key.Key_Escape: b"\x1b",
    }

    FKEYS = {
        Qt.Key.Key_F1: b"\x1bOP",
        Qt.Key.Key_F2: b"\x1bOQ",
        Qt.Key.Key_F3: b"\x1bOR",
        Qt.Key.Key_F4: b"\x1bOS",
        Qt.Key.Key_F5: b"\x1b[15~",
        Qt.Key.Key_F6: b"\x1b[17~",
        Qt.Key.Key_F7: b"\x1b[18~",
        Qt.Key.Key_F8: b"\x1b[19~",
        Qt.Key.Key_F9: b"\x1b[20~",
        Qt.Key.Key_F10: b"\x1b[21~",
        Qt.Key.Key_F11: b"\x1b[23~",
        Qt.Key.Key_F12: b"\x1b[24~",
    }

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setObjectName("terminal")
        self.setReadOnly(True)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setUndoRedoEnabled(False)
        self.setMaximumBlockCount(8000)
        self.setLineWrapMode(QPlainTextEdit.LineWrapMode.WidgetWidth)
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.customContextMenuRequested.connect(self._show_menu)
        self.encoding = "utf-8"
        self.strip_ansi_enabled = True
        self.input_enabled = True
        self.local_echo = False
        self._decoder = codecs.getincrementaldecoder(self.encoding)(errors="replace")
        self._ansi = AnsiStripper()
        self._font_family = "Cascadia Mono"
        self.set_font_size(10.5)
        self._show_welcome = True

    # -- 外观 -------------------------------------------------------------
    def set_font_size(self, size: float) -> None:
        font = QFont(self._font_family, 1)
        font.setStyleHint(QFont.StyleHint.Monospace)
        font.setFixedPitch(True)
        font.setPointSizeF(float(size))
        self.setFont(font)
        self.document().setDefaultFont(font)

    def reset_decoder(self, encoding: Optional[str] = None) -> None:
        if encoding:
            self.encoding = encoding
        self._decoder = codecs.getincrementaldecoder(self.encoding)(errors="replace")
        self._ansi = AnsiStripper()

    def clear_screen(self) -> None:
        self.clear()
        self.reset_decoder()

    # -- 输出 -------------------------------------------------------------
    def append_bytes(self, data: bytes) -> None:
        try:
            text = self._decoder.decode(data)
        except Exception:
            text = data.decode(self.encoding, errors="replace")
        if not text:
            return
        if self.strip_ansi_enabled:
            text = self._ansi.feed(text)
        else:
            text = text
        text = text.replace("\r\n", "\n").replace("\r", "\n")
        text = text.replace("\x00", "")
        self._insert_text(text)

    def append_text(self, text: str) -> None:
        self._insert_text(text)

    def _insert_text(self, text: str) -> None:
        if not text:
            return
        bar = self.verticalScrollBar()
        at_bottom = bar.value() >= bar.maximum() - 4
        cursor = self.textCursor()
        cursor.movePosition(QTextCursor.MoveOperation.End)
        cursor.insertText(text)
        if at_bottom:
            self.setTextCursor(cursor)
            self.ensureCursorVisible()

    def append_message(self, text: str, color: str = "#3B82F6") -> None:
        cursor = self.textCursor()
        cursor.movePosition(QTextCursor.MoveOperation.End)
        fmt = QTextCharFormat()
        fmt.setForeground(QColor(color))
        if not self.toPlainText().endswith("\n") and self.toPlainText():
            cursor.insertText("\n")
        cursor.insertText(f"[{text}]\n", fmt)
        self.setTextCursor(cursor)
        self.ensureCursorVisible()

    def echo(self, text: str) -> None:
        self._insert_text(text)

    # -- 键盘 -------------------------------------------------------------
    def keyPressEvent(self, event: QKeyEvent) -> None:
        key = event.key()
        mods = event.modifiers()
        ctrl = bool(mods & Qt.KeyboardModifier.ControlModifier)
        shift = bool(mods & Qt.KeyboardModifier.ShiftModifier)
        alt = bool(mods & Qt.KeyboardModifier.AltModifier)

        if not self.input_enabled:
            event.accept()
            return

        # 复制 / 粘贴
        if ctrl and shift and key == Qt.Key.Key_C:
            self.copy()
            return
        if ctrl and key == Qt.Key.Key_C and not shift:
            if self.textCursor().hasSelection():
                self.copy()
            else:
                self._emit(b"\x03")
            return
        if ctrl and key == Qt.Key.Key_V:
            self._paste()
            return
        if ctrl and shift and key == Qt.Key.Key_A:
            self.selectAll()
            return

        if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            if ctrl:
                self._emit(b"\n", echo=False)
            elif shift:
                self._emit(b"\n", echo=False)
            else:
                self._emit(b"\r", echo=False)
            return
        if key == Qt.Key.Key_Backspace:
            self._emit(b"\x7f", echo=False)
            return
        if key in self.FKEYS:
            self._emit(self.FKEYS[key], echo=False)
            return
        if key in self.KEY_SEQUENCES:
            self._emit(self.KEY_SEQUENCES[key], echo=False)
            return
        if ctrl and Qt.Key.Key_A <= key <= Qt.Key.Key_Z:
            self._emit(bytes([key - Qt.Key.Key_A + 1]), echo=False)
            return
        if alt:
            text = event.text()
            if text:
                self._emit(b"\x1b" + text.encode(self.encoding, errors="replace"), echo=False)
                return

        text = event.text()
        if text and not ctrl:
            self._emit(text.encode(self.encoding, errors="replace"), echo=True)
            return

        event.accept()

    def _emit(self, data: bytes, echo: bool = False) -> None:
        self.send.emit(data)
        if echo and self.local_echo:
            self._insert_text(data.decode(self.encoding, errors="replace"))

    def _paste(self) -> None:
        text = QApplication.clipboard().text()
        if not text:
            return
        text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\n", "\r")
        self.send.emit(text.encode(self.encoding, errors="replace"))
        if self.local_echo:
            self._insert_text(text.replace("\r", "\n"))

    # -- 拖放 -------------------------------------------------------------
    def dragEnterEvent(self, event) -> None:  # noqa: N802 - Qt 接口
        # 交给主窗口处理：拖入文件后加入快速发送列表，而不是把文本插进终端。
        event.ignore()

    def dropEvent(self, event) -> None:  # noqa: N802 - Qt 接口
        event.ignore()

    # -- 右键菜单 ---------------------------------------------------------
    def _show_menu(self, pos) -> None:
        menu = QMenu(self)
        menu.addAction("复制", self.copy)
        menu.addAction("粘贴", self._paste)
        menu.addSeparator()
        menu.addAction("全选", self.selectAll)
        menu.addAction("清屏", self.clear_screen)
        menu.exec(self.mapToGlobal(pos))

    def sizeHint(self) -> QSize:
        return QSize(900, 520)
