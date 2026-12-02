"""后台传输线程。"""

from __future__ import annotations

from PyQt6.QtCore import QThread, pyqtSignal

from ..core.common import Progress, TransferCancelled, TransferResult
from ..core.protocols.base import TransferSession


class TransferWorker(QThread):
    progress = pyqtSignal(object)      # Progress
    succeeded = pyqtSignal(object)     # TransferResult
    failed = pyqtSignal(str)
    cancelled = pyqtSignal()

    def __init__(self, session: TransferSession, parent=None) -> None:
        super().__init__(parent)
        self.session = session
        # 协议层的进度回调直接转发为 Qt 信号（跨线程自动排队）
        self.session.progress = self.progress.emit

    def run(self) -> None:
        try:
            result = self.session.run()
        except TransferCancelled:
            self.cancelled.emit()
        except Exception as exc:  # noqa: BLE001 - 展示给用户
            self.failed.emit(str(exc) or exc.__class__.__name__)
        else:
            self.succeeded.emit(result)

    def cancel(self) -> None:
        self.session.request_cancel()
