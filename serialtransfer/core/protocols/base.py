"""传输会话基类。"""

from __future__ import annotations

import os
import threading
from typing import Optional

from ..common import ByteStream, ProgressCallback, TransferCancelled, TransferResult


class TransferSession:
    """所有协议会话的基类。

    协议实现只需要在 :meth:`run` 中完成传输，并定期调用
    :meth:`_check_cancel` 与进度回调。取消通过 Event 协作完成。
    """

    name = "传输"

    #: 接收类会话的保存目录；发送类会话保持 None。
    directory: Optional[str] = None

    #: 是否支持传输过程中更改保存目录（按目录保存文件的接收类协议为 True）。
    #: 单文件协议在开始时就已经确定了完整路径，无法中途切换。
    destination_mutable = False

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

    def set_destination(self, directory: str) -> str:
        """切换保存目录，之后到达的文件写入新目录。

        返回规范化后的绝对路径。目录不存在时会尝试创建。
        """
        target = os.path.abspath(os.path.expanduser(directory))
        os.makedirs(target, exist_ok=True)
        self.directory = target
        return target

    def _check_cancel(self) -> None:
        if self.cancel.is_set():
            raise TransferCancelled("传输已取消")
