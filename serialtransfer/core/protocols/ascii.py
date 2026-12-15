"""ASCII / 原始二进制发送与接收。"""

from __future__ import annotations

import os
import threading
import time
from typing import Optional

from ..common import (
    ByteStream,
    ProgressCallback,
    ProgressReporter,
    TransferCancelled,
    TransferError,
    TransferResult,
    TransferTimeout,
    check_cancel,
    human_size,
    safe_filename,
    unique_path,
)
from .base import TransferSession


def _convert_newlines(data: bytes, mode: str) -> bytes:
    if mode == "crlf":
        return data.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
    if mode == "lf":
        return data.replace(b"\r\n", b"\n")
    return data


class AsciiSender(TransferSession):
    """把文本文件按可选换行转换与节奏发送到串口。"""

    name = "ASCII 发送"
    supports_pause = True

    def __init__(
        self,
        stream: ByteStream,
        path: str,
        progress: Optional[ProgressCallback] = None,
        cancel: Optional[threading.Event] = None,
        newline: str = "crlf",
        line_delay: float = 0.0,
        char_delay: float = 0.0,
    ) -> None:
        super().__init__(stream, progress, cancel)
        self.path = path
        self.newline = newline
        self.line_delay = max(0.0, line_delay)
        self.char_delay = max(0.0, char_delay)

    def run(self) -> TransferResult:
        with open(self.path, "rb") as fh:
            raw = fh.read()
        data = _convert_newlines(raw, self.newline)
        reporter = ProgressReporter(self.progress, len(data), os.path.basename(self.path))
        reporter.update(0, "发送中", force=True)
        chunk_size = 256
        sent = 0
        for start in range(0, len(data), chunk_size):
            self._check_cancel()
            self._wait_if_paused()
            chunk = data[start:start + chunk_size]
            self.stream.write(chunk)
            sent += len(chunk)
            reporter.update(sent, "发送中")
            if self.line_delay:
                time.sleep(self.line_delay * chunk.count(b"\n"))
            if self.char_delay:
                time.sleep(self.char_delay * len(chunk))
        reporter.update(sent, "完成", force=True)
        return TransferResult([self.path], sent, f"ASCII 发送完成：{human_size(sent)}")


class BinarySender(TransferSession):
    """原样发送文件，不做任何转换。"""

    name = "二进制发送"
    supports_pause = True

    def __init__(
        self,
        stream: ByteStream,
        path: str,
        progress: Optional[ProgressCallback] = None,
        cancel: Optional[threading.Event] = None,
        chunk_delay: float = 0.0,
    ) -> None:
        super().__init__(stream, progress, cancel)
        self.path = path
        self.chunk_delay = max(0.0, chunk_delay)

    def run(self) -> TransferResult:
        size = os.path.getsize(self.path)
        reporter = ProgressReporter(self.progress, size, os.path.basename(self.path))
        reporter.update(0, "发送中", force=True)
        sent = 0
        with open(self.path, "rb") as fh:
            while True:
                self._check_cancel()
                self._wait_if_paused()
                chunk = fh.read(4096)
                if not chunk:
                    break
                self.stream.write(chunk)
                sent += len(chunk)
                reporter.update(sent, "发送中")
                if self.chunk_delay:
                    time.sleep(self.chunk_delay)
        reporter.update(sent, "完成", force=True)
        return TransferResult([self.path], sent, f"二进制发送完成：{human_size(sent)}")


class RawReceiver(TransferSession):
    """持续接收串口数据直到用户停止（或空闲超时），保存为文件。

    “接收 ASCII”和“接收二进制”共用本实现；取消视为正常结束。
    """

    name = "ASCII 接收"

    def __init__(
        self,
        stream: ByteStream,
        directory: str,
        filename: str = "received.bin",
        progress: Optional[ProgressCallback] = None,
        cancel: Optional[threading.Event] = None,
        idle_timeout: float = 0.0,
        overwrite: bool = False,
    ) -> None:
        super().__init__(stream, progress, cancel)
        self.directory = directory
        self.filename = filename
        self.idle_timeout = max(0.0, idle_timeout)
        self.overwrite = overwrite

    def run(self) -> TransferResult:
        os.makedirs(self.directory, exist_ok=True)
        path = os.path.join(self.directory, safe_filename(self.filename))
        if os.path.exists(path) and not self.overwrite:
            path = unique_path(self.directory, self.filename)
        tmp = path + ".part"
        reporter = ProgressReporter(self.progress, 0, os.path.basename(path))
        reporter.update(0, "等待数据…（点击停止结束接收）", force=True)
        received = 0
        last_data = time.monotonic()
        try:
            with open(tmp, "wb") as fh:
                while True:
                    if self.cancel.is_set():
                        break
                    data = self.stream.read(4096, 0.2)
                    if data:
                        fh.write(data)
                        received += len(data)
                        last_data = time.monotonic()
                        reporter.update(received, "接收中")
                    elif self.idle_timeout and time.monotonic() - last_data > self.idle_timeout:
                        break
            os.replace(tmp, path)
        except BaseException:
            try:
                os.remove(tmp)
            except OSError:
                pass
            raise
        reporter.update(received, "完成", force=True)
        return TransferResult([path], received,
                              f"接收结束：{human_size(received)}，已保存到 {path}")
