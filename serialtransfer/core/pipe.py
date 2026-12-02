"""内存字节管道，用于协议自测（无需真实串口）。"""

from __future__ import annotations

import threading
import time


class MemoryPipe:
    """一对相互连接的内存端点，模拟全双工串口。"""

    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._buf_a = bytearray()  # 发给 A 的数据
        self._buf_b = bytearray()  # 发给 B 的数据
        self._closed = False
        self.a = MemoryEndpoint(self, "a")
        self.b = MemoryEndpoint(self, "b")

    def _write(self, target: str, data: bytes) -> None:
        with self._cond:
            if self._closed:
                raise OSError("管道已关闭")
            if target == "a":
                self._buf_a.extend(data)
            else:
                self._buf_b.extend(data)
            self._cond.notify_all()

    def _read(self, source: str, max_bytes: int, timeout: float) -> bytes:
        buf = self._buf_a if source == "a" else self._buf_b
        deadline = time.monotonic() + max(0.0, timeout)
        with self._cond:
            while not buf:
                if self._closed:
                    return b""
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return b""
                self._cond.wait(remaining)
            n = min(max_bytes, len(buf))
            data = bytes(buf[:n])
            del buf[:n]
            return data

    def _flush(self, source: str) -> None:
        buf = self._buf_a if source == "a" else self._buf_b
        with self._cond:
            buf.clear()

    def close(self) -> None:
        with self._cond:
            self._closed = True
            self._cond.notify_all()


class MemoryEndpoint:
    def __init__(self, pipe: MemoryPipe, name: str) -> None:
        self.pipe = pipe
        self.name = name
        self.tx_count = 0
        self.rx_count = 0
        self._closed = False

    def write(self, data: bytes) -> None:
        if self._closed:
            raise OSError("端点已关闭")
        self.tx_count += len(data)
        self.pipe._write("b" if self.name == "a" else "a", data)

    def read(self, max_bytes: int, timeout: float) -> bytes:
        data = self.pipe._read(self.name, max_bytes, timeout)
        self.rx_count += len(data)
        return data

    def flush_input(self) -> None:
        self.pipe._flush(self.name)

    def close(self) -> None:
        self._closed = True
