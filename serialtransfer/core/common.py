"""协议公共设施：异常、超时读写、CRC、进度回调与格式化。"""

from __future__ import annotations

import math
import os
import threading
import time
from dataclasses import dataclass, field
from typing import Callable, Optional, Protocol, runtime_checkable


# ---------------------------------------------------------------------------
# 异常
# ---------------------------------------------------------------------------
class TransferError(Exception):
    """传输失败。消息会直接显示给用户。"""


class TransferTimeout(TransferError):
    """等待对端数据超时。"""


class TransferCancelled(TransferError):
    """用户取消。"""


class ProtocolError(TransferError):
    """对端数据不符合协议。"""


# ---------------------------------------------------------------------------
# 字节流接口
# ---------------------------------------------------------------------------
@runtime_checkable
class ByteStream(Protocol):
    """协议层使用的最小字节流接口（串口或内存管道）。"""

    def write(self, data: bytes) -> None:  # pragma: no cover - protocol
        ...

    def read(self, max_bytes: int, timeout: float) -> bytes:  # pragma: no cover
        """最多读取 max_bytes 字节；超时返回 b""。"""
        ...

    def flush_input(self) -> None:  # pragma: no cover
        ...


def check_cancel(cancel: Optional[threading.Event]) -> None:
    if cancel is not None and cancel.is_set():
        raise TransferCancelled("传输已取消")


def read_exact(
    stream: ByteStream,
    count: int,
    timeout: float,
    cancel: Optional[threading.Event] = None,
) -> bytes:
    """读取恰好 count 字节，超时抛 TransferTimeout。"""
    if count <= 0:
        return b""
    buf = bytearray()
    deadline = time.monotonic() + timeout
    while len(buf) < count:
        check_cancel(cancel)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TransferTimeout(f"等待数据超时（已收到 {len(buf)}/{count} 字节）")
        chunk = stream.read(count - len(buf), min(remaining, 0.25))
        if chunk:
            buf.extend(chunk)
    return bytes(buf)


def read_byte(
    stream: ByteStream,
    timeout: float,
    cancel: Optional[threading.Event] = None,
) -> Optional[int]:
    """读取一个字节，超时返回 None。"""
    data = read_some(stream, 1, timeout, cancel)
    return data[0] if data else None


def read_some(
    stream: ByteStream,
    count: int,
    timeout: float,
    cancel: Optional[threading.Event] = None,
) -> bytes:
    """读取至多 count 字节；超时返回 b""（不抛异常）。"""
    check_cancel(cancel)
    deadline = time.monotonic() + timeout
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return b""
        chunk = stream.read(count, min(remaining, 0.25))
        if chunk:
            return chunk
        check_cancel(cancel)


def write_all(stream: ByteStream, data: bytes) -> None:
    if data:
        stream.write(data)


# ---------------------------------------------------------------------------
# CRC
# ---------------------------------------------------------------------------
def crc16(data: bytes, crc: int = 0) -> int:
    """CRC-16/XMODEM：poly=0x1021，init=0，不反射。"""
    for byte in data:
        crc ^= byte << 8
        for _ in range(8):
            if crc & 0x8000:
                crc = ((crc << 1) ^ 0x1021) & 0xFFFF
            else:
                crc = (crc << 1) & 0xFFFF
    return crc & 0xFFFF


def crc32(data: bytes, crc: int = 0) -> int:
    """CRC-32（ZMODEM ZCRCW 用，反射多项式 0xEDB88320）。"""
    crc = crc ^ 0xFFFFFFFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ 0xEDB88320 if crc & 1 else crc >> 1
    return crc ^ 0xFFFFFFFF


def checksum8(data: bytes) -> int:
    return sum(data) & 0xFF


# ---------------------------------------------------------------------------
# 进度
# ---------------------------------------------------------------------------
@dataclass
class Progress:
    filename: str = ""
    transferred: int = 0
    total: int = 0
    index: int = 0
    count: int = 1
    message: str = ""
    bytes_per_second: float = 0.0
    elapsed: float = 0.0

    @property
    def percent(self) -> float:
        if self.total <= 0:
            return 0.0
        return min(100.0, self.transferred * 100.0 / self.total)


@dataclass
class TransferResult:
    files: list[str] = field(default_factory=list)
    bytes_transferred: int = 0
    message: str = "完成"
    #: 传输耗时（秒），由 TransferWorker 在会话结束时填写。
    duration: float = 0.0
    #: 数据帧错误次数（CRC 校验失败、帧错位要求重发等）；None 表示该协议不统计。
    frame_errors: Optional[int] = None


ProgressCallback = Callable[[Progress], None]


class ProgressReporter:
    """限制回调频率（默认 10 次/秒），并计算实时速度。"""

    def __init__(
        self,
        callback: Optional[ProgressCallback],
        total: int,
        filename: str = "",
        index: int = 0,
        count: int = 1,
        min_interval: float = 0.1,
    ) -> None:
        self.callback = callback
        self.filename = filename
        self.total = total
        self.index = index
        self.count = count
        self.min_interval = min_interval
        self.started = time.monotonic()
        self._last_time = 0.0
        self._last_bytes = 0
        self._speed = 0.0
        self._last_emitted = -1

    def update(self, transferred: int, message: str = "", force: bool = False) -> None:
        if self.callback is None:
            return
        now = time.monotonic()
        if not force and now - self._last_time < self.min_interval:
            return
        dt = now - self._last_time if self._last_time else 0.0
        if dt > 0:
            inst = (transferred - self._last_bytes) / dt
            # 指数平滑，显示更稳定
            self._speed = inst if self._speed <= 0 else self._speed * 0.65 + inst * 0.35
        self._last_time = now
        self._last_bytes = transferred
        self._last_emitted = transferred
        self.callback(
            Progress(
                filename=self.filename,
                transferred=transferred,
                total=self.total,
                index=self.index,
                count=self.count,
                message=message,
                bytes_per_second=self._speed,
                elapsed=now - self.started,
            )
        )


# ---------------------------------------------------------------------------
# 格式化
# ---------------------------------------------------------------------------
def file_key(path: str) -> str:
    """比对“同一个文件”用的键：绝对路径、Windows 下忽略大小写。"""
    return os.path.normcase(os.path.abspath(os.path.expanduser(path)))


def human_size(num: float) -> str:
    num = float(num)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(num) < 1024.0 or unit == "TB":
            if unit == "B":
                return f"{int(num)} B"
            return f"{num:.2f} {unit}"
        num /= 1024.0
    return f"{num:.2f} TB"


def human_speed(num: float) -> str:
    return f"{human_size(num)}/s"


def human_time(seconds: float) -> str:
    if not math.isfinite(seconds) or seconds < 0:
        return "--:--"
    seconds = int(round(seconds))
    if seconds < 60:
        return f"00:{seconds:02d}"
    if seconds < 3600:
        return f"{seconds // 60:02d}:{seconds % 60:02d}"
    return f"{seconds // 3600}:{(seconds % 3600) // 60:02d}:{seconds % 60:02d}"


def format_eta(done: int, total: int, speed: float) -> str:
    if total <= 0 or speed <= 0:
        return "--:--"
    return human_time(max(0.0, (total - done) / speed))


def format_duration(seconds: float) -> str:
    """把秒数写成“7.2 秒 / 1 分 05 秒 / 1 小时 12 分”。"""
    if not math.isfinite(seconds) or seconds < 0:
        return "--"
    if seconds < 10:
        return f"{seconds:.1f} 秒"
    if seconds < 60:
        return f"{seconds:.0f} 秒"
    total = int(round(seconds))
    if total < 3600:
        return f"{total // 60} 分 {total % 60:02d} 秒"
    return f"{total // 3600} 小时 {(total % 3600) // 60} 分"


def average_speed(result: TransferResult) -> float:
    """平均速率（字节/秒）；数据不足时返回 0。"""
    if result.duration <= 0 or result.bytes_transferred <= 0:
        return 0.0
    return result.bytes_transferred / result.duration


def format_transfer_summary(result: TransferResult) -> str:
    """完成提示：原始消息 + 用时 + 平均速率 + 数据帧错误次数。"""
    parts = [result.message or "传输完成"]
    if result.duration > 0:
        parts.append(f"用时 {format_duration(result.duration)}")
        speed = average_speed(result)
        if speed > 0 and result.duration >= 0.05:
            parts.append(f"平均 {human_speed(speed)}")
    if result.frame_errors is not None:
        parts.append(f"数据帧错误 {result.frame_errors} 次")
    return "，".join(parts)


def safe_filename(name: str) -> str:
    """从对端文件名中去掉路径与非法字符，防止目录穿越。"""
    name = name.replace("\\", "/").split("/")[-1].strip().strip("\x00")
    name = name.replace(":", "_").replace("*", "_").replace("?", "_")
    name = name.replace('"', "_").replace("<", "_").replace(">", "_").replace("|", "_")
    name = name.rstrip(" .")
    if name in ("", ".", ".."):
        return "received.bin"
    stem, ext = os.path.splitext(name)
    reserved = {"CON", "PRN", "AUX", "NUL",
                "COM1", "COM2", "COM3", "COM4", "COM5", "COM6", "COM7", "COM8", "COM9",
                "LPT1", "LPT2", "LPT3", "LPT4", "LPT5", "LPT6", "LPT7", "LPT8", "LPT9"}
    if stem.upper() in reserved:
        name = "_" + name
    return name


def unique_path(directory: str, filename: str) -> str:
    """若文件存在则追加 (1)、(2)…。"""
    filename = safe_filename(filename)
    stem, ext = os.path.splitext(filename)
    candidate = os.path.join(directory, filename)
    n = 1
    while os.path.exists(candidate):
        candidate = os.path.join(directory, f"{stem} ({n}){ext}")
        n += 1
    return candidate
