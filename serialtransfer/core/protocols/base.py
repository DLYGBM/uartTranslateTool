"""传输会话基类。"""

from __future__ import annotations

import threading
from typing import Optional

from ..common import ByteStream, ProgressCallback, TransferCancelled, TransferResult


class TransferSession:
    """所有协议会话的基类。

    协议实现只需要在 :meth:`run` 中完成传输，并定期调用
    :meth:`_check_cancel` 与进度回调。取消通过 Event 协作完成。
    """

    name = "传输"

    def __init__(
        self,
        stream: ByteStream,
        progress: Optional[ProgressCallback] = None,
        cancel: Optional[threading.Event] = None,
    ) -> None:
        self.stream = stream
        self.progress = progress
        self.cancel = cancel or threading.Event()

    def run(self) -> TransferResult:  # pragma: no cover - 抽象方法
        raise NotImplementedError

    def request_cancel(self) -> None:
        self.cancel.set()

    def _check_cancel(self) -> None:
        if self.cancel.is_set():
            raise TransferCancelled("传输已取消")
