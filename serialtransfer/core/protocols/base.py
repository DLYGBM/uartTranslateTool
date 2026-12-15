"""传输会话基类。"""

from __future__ import annotations

import os
import threading
import time
from typing import Callable, Optional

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

    #: 是否支持暂停/继续。目前只有发送方向支持。暂停期间各协议会尽量维持
    #: 对端会话（重发已确认的数据或少量放行），继续后从当前位置接着传。
    #: 接收方向是对端在发数据，本地无法安全地暂停。
    supports_pause = False

    #: 暂停期间重发已确认数据单元（保活）的间隔（秒）。
    pause_keepalive_interval = 4.0

    def __init__(
        self,
        stream: ByteStream,
        progress: Optional[ProgressCallback] = None,
        cancel: Optional[threading.Event] = None,
    ) -> None:
        self.stream = stream
        self.progress = progress
        self.cancel = cancel or threading.Event()
        self._pause_cond = threading.Condition()
        self._pause_requested = False
        self._pause_started = 0.0
        self._paused_total = 0.0

    def run(self) -> TransferResult:  # pragma: no cover - 抽象方法
        raise NotImplementedError

    def request_cancel(self) -> None:
        self.cancel.set()

    # ------------------------------------------------------------------
    # 暂停 / 继续
    # ------------------------------------------------------------------
    def request_pause(self) -> bool:
        """请求暂停。协议不支持或已经暂停时返回 False。"""
        with self._pause_cond:
            if not self.supports_pause or self._pause_requested:
                return False
            self._pause_requested = True
            self._pause_started = time.monotonic()
            return True

    def request_resume(self) -> None:
        with self._pause_cond:
            if not self._pause_requested:
                return
            self._paused_total += time.monotonic() - self._pause_started
            self._pause_requested = False
            self._pause_cond.notify_all()

    @property
    def paused(self) -> bool:
        return self._pause_requested

    @property
    def paused_seconds(self) -> float:
        """累计暂停时间（秒）；暂停中时包含当前这一段。"""
        with self._pause_cond:
            total = self._paused_total
            if self._pause_requested:
                total += time.monotonic() - self._pause_started
            return total

    def _wait_if_paused(self, keepalive: Optional[Callable[[], None]] = None) -> bool:
        """在协议安全点阻塞，直到用户继续或取消。

        ``keepalive`` 在暂停期间会被反复调用，各协议用它排空对端的重发请求，
        并维持对端会话，避免对端超时中止。返回本次是否真的暂停过。
        """
        self._check_cancel()
        with self._pause_cond:
            if not self._pause_requested:
                return False
        while True:
            self._check_cancel()
            if keepalive is not None:
                keepalive()
            with self._pause_cond:
                if not self._pause_requested:
                    return True
                self._pause_cond.wait(0.1)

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
