"""后台传输线程。"""

from __future__ import annotations

import time

from PyQt6.QtCore import QThread, pyqtSignal

from ..core.common import (
    TransferCancelled,
    TransferResult,
    format_duration,
)
from ..core.protocols.base import TransferSession


class TransferWorker(QThread):
    progress = pyqtSignal(object)      # Progress
    succeeded = pyqtSignal(object)     # TransferResult
    failed = pyqtSignal(str)
    cancelled = pyqtSignal()
    pause_ready = pyqtSignal(bool)     # DPUART：暂停握手/继续握手完成

    def __init__(self, session: TransferSession, parent=None) -> None:
        super().__init__(parent)
        self.session = session
        # 协议层的进度回调直接转发为 Qt 信号（跨线程自动排队）
        self.session.progress = self.progress.emit
        # 支持暂停握手的协议（DPUART）在可以安全断开串口时通知界面
        if hasattr(self.session, "on_pause_ready"):
            self.session.on_pause_ready = self.pause_ready.emit
        self.duration = 0.0

    def run(self) -> None:
        started = time.monotonic()
        try:
            result = self.session.run()
        except TransferCancelled:
            self.duration = self._elapsed(started)
            self.cancelled.emit()
        except Exception as exc:  # noqa: BLE001 - 展示给用户
            self.duration = self._elapsed(started)
            detail = str(exc) or exc.__class__.__name__
            self.failed.emit(f"{detail}（用时 {format_duration(self.duration)}）")
        else:
            self.duration = self._elapsed(started)
            # 让界面统计“用时 / 平均速率”，各协议无需各自实现
            result.duration = self.duration
            self.succeeded.emit(result)

    def _elapsed(self, started: float) -> float:
        """实际传输耗时，扣除用户暂停的时间（平均速率不因暂停变慢）。"""
        paused = getattr(self.session, "paused_seconds", 0.0)
        return max(0.0, time.monotonic() - started - paused)

    def cancel(self) -> None:
        self.session.request_cancel()

    def pause(self) -> bool:
        return self.session.request_pause()

    def resume(self) -> None:
        self.session.request_resume()
