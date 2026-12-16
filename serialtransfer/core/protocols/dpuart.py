"""DPUART：支持暂停帧/继续帧、断开串口后可续传的自定义串口文件协议。

设计目标
--------
1. 两端都运行本软件时，文件传输不依赖 ZMODEM 的时序；
2. 每个数据包带 CRC32，接收方校验失败回复 NAK，发送方自动重发；
3. 包大小可配置；
4. 发送方可以发送 PAUSE 帧，接收方确认后双方进入暂停态。暂停态下发送方
   不再发送数据，接收方只读取控制帧，因此可以真正关闭串口、拔掉 USB 转
   串口线；重新打开串口后发送方发送 RESUME 帧，接收方回 RESUME_ACK，
   从已确认的位置继续。

帧格式（转义前，全部小端）::

    +---------+------+---------+--------+--------+--------+---------+-------+
    | 版本 1B | 类型 | 会话 4B | 序号   | 值     | 长度   | 数据    | CRC32 |
    +---------+------+---------+--------+--------+--------+---------+-------+
                                  4B       8B      2B      len      4B

``值`` 字段在不同帧里分别表示：文件大小、数据偏移、ACK/NAK 的期望偏移、
暂停/继续时的已确认偏移。``CRC32`` 覆盖从版本到数据的全部字节。

线上每帧是 ``0x7E + 转义后的帧 + 0x7E``。0x7E、0x7D、0x11、0x13 会被
转义（0x7D + 原字节 ^ 0x20），避免被终端或 XON/XOFF 流控误当成控制字符。
"""

from __future__ import annotations

import hashlib
import os
import secrets
import struct
import threading
import time
import zlib
from dataclasses import dataclass
from typing import Optional

from ..common import (
    ByteStream,
    ProgressCallback,
    ProgressReporter,
    ProtocolError,
    TransferCancelled,
    TransferError,
    TransferResult,
    TransferTimeout,
    check_cancel,
    file_key,
    human_size,
    safe_filename,
    unique_path,
)
from .base import TransferSession

PROTOCOL_VERSION = 1

# 帧定界与转义
FRAME_FLAG = 0x7E
FRAME_ESC = 0x7D
_ESCAPE_XOR = 0x20

# 包大小
MIN_PACKET_SIZE = 128
MAX_PACKET_SIZE = 16384
DEFAULT_PACKET_SIZE = 4096

# 帧类型
F_START = 1
F_START_ACK = 2
F_DATA = 3
F_ACK = 4
F_NAK = 5
F_PAUSE = 6
F_PAUSE_ACK = 7
F_RESUME = 8
F_RESUME_ACK = 9
F_END = 10
F_DONE = 11
F_ERROR = 12
F_CANCEL = 13

#: F_START_ACK 的 seq 字段携带的能力位：接收端支持多会话（暂停一个会话时
#: 仍可接收其他会话）。旧接收端该字段是 0，新发送端据此做兼容性降级。
MULTI_SESSION_ACK = 1

#: 帧头：版本、类型、会话、序号、值、长度
_HEADER = struct.Struct("<BBIIQH")
_CRC = struct.Struct("<I")
_MAX_FRAME_BYTES = (MAX_PACKET_SIZE + _HEADER.size + _CRC.size) * 2 + 16

MAX_RETRIES = 30


class DpuartFrameError(ProtocolError):
    """帧不完整、格式错误或 CRC32 校验失败。"""


@dataclass
class Frame:
    ftype: int
    session: int
    seq: int = 0
    value: int = 0
    payload: bytes = b""


def _escape(data: bytes) -> bytes:
    data = data.replace(b"\x7d", b"\x7d\x5d")
    data = data.replace(b"\x7e", b"\x7d\x5e")
    data = data.replace(b"\x11", b"\x7d\x31")
    data = data.replace(b"\x13", b"\x7d\x33")
    return data


def _unescape(data: bytes) -> bytes:
    data = data.replace(b"\x7d\x31", b"\x11")
    data = data.replace(b"\x7d\x33", b"\x13")
    data = data.replace(b"\x7d\x5e", b"\x7e")
    data = data.replace(b"\x7d\x5d", b"\x7d")
    return data


def encode_frame(
    ftype: int,
    session: int = 0,
    seq: int = 0,
    value: int = 0,
    payload: bytes = b"",
) -> bytes:
    payload = bytes(payload)
    if len(payload) > MAX_PACKET_SIZE:
        raise ValueError(f"数据包过大：{len(payload)} > {MAX_PACKET_SIZE}")
    body = _HEADER.pack(
        PROTOCOL_VERSION,
        ftype & 0xFF,
        session & 0xFFFFFFFF,
        seq & 0xFFFFFFFF,
        value & 0xFFFFFFFFFFFFFFFF,
        len(payload),
    ) + payload
    body += _CRC.pack(zlib.crc32(body) & 0xFFFFFFFF)
    return bytes((FRAME_FLAG,)) + _escape(body) + bytes((FRAME_FLAG,))


def decode_frame(raw: bytes) -> Frame:
    body = _unescape(raw)
    if len(body) < _HEADER.size + _CRC.size:
        raise DpuartFrameError("帧长度不足")
    version, ftype, session, seq, value, length = _HEADER.unpack_from(body, 0)
    if version != PROTOCOL_VERSION:
        raise DpuartFrameError(f"不支持的协议版本：{version}")
    if length > MAX_PACKET_SIZE:
        raise DpuartFrameError(f"帧数据长度无效：{length}")
    end = _HEADER.size + length
    if len(body) != end + _CRC.size:
        raise DpuartFrameError("帧长度与帧头不符")
    expected = _CRC.unpack_from(body, end)[0]
    if (zlib.crc32(body[:end]) & 0xFFFFFFFF) != expected:
        raise DpuartFrameError("CRC32 校验失败")
    return Frame(ftype, session, seq, value, body[_HEADER.size:end])


class DpuartFrameIO:
    """从字节流中按 0x7E 定界解析 DPUART 帧。"""

    def __init__(self, stream: ByteStream, cancel: Optional[threading.Event] = None) -> None:
        self.stream = stream
        self.cancel = cancel
        self._buf = bytearray()
        self._segments: list[bytes] = []

    def _extract(self) -> None:
        while True:
            index = self._buf.find(FRAME_FLAG)
            if index < 0:
                if len(self._buf) > _MAX_FRAME_BYTES:
                    # 长时间没有定界符，只可能是噪声或没同步上
                    self._buf.clear()
                return
            segment = bytes(self._buf[:index])
            del self._buf[:index + 1]
            if segment:
                self._segments.append(segment)

    def read_frame(self, timeout: float) -> Optional[Frame]:
        """读取一帧；超时返回 None；帧错误抛 DpuartFrameError。"""
        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            check_cancel(self.cancel)
            if self._segments:
                return decode_frame(self._segments.pop(0))
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            chunk = self.stream.read(4096, min(0.2, remaining))
            if chunk:
                self._buf.extend(chunk)
                self._extract()
            else:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                # 串口关闭时 read 会立即返回空，避免空转
                time.sleep(min(0.01, remaining))


def find_dpuart_request(data: bytes) -> Optional[int]:
    """在终端字节流中查找完整的 DPUART START 帧。

    返回该帧起始 0x7E 在 ``data`` 中的偏移；没有找到则返回 None。
    只识别类型为 START 且 CRC32 校验通过的帧，避免把普通二进制数据显示
    误当成自动接收请求。
    """
    pos = 0
    flag = bytes((FRAME_FLAG,))
    while True:
        start = data.find(flag, pos)
        if start < 0:
            return None
        end = data.find(flag, start + 1)
        if end < 0:
            return None
        segment = data[start + 1:end]
        if segment:
            try:
                frame = decode_frame(segment)
            except DpuartFrameError:
                frame = None
            if frame is not None and frame.ftype == F_START:
                return start
        pos = start + 1


def _sha256_file(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _start_payload(path: str, digest: str, name: Optional[str] = None) -> bytes:
    filename = name or os.path.basename(path)
    encoded_name = filename.encode("utf-8", errors="replace")
    return encoded_name + b"\0" + digest.encode("ascii")


def _parse_start_payload(payload: bytes) -> tuple[str, str]:
    parts = payload.split(b"\0")
    if len(parts) != 2 or not parts[0]:
        raise ValueError("START 帧元数据格式错误")
    try:
        name = parts[0].decode("utf-8")
        digest = parts[1].decode("ascii")
    except UnicodeDecodeError as exc:
        raise ValueError("START 帧文件名或校验值编码错误") from exc
    if len(digest) != 64 or any(c not in "0123456789abcdefABCDEF" for c in digest):
        raise ValueError("SHA-256 校验值格式错误")
    return name, digest.lower()


def _error_text(frame: Frame) -> str:
    return frame.payload.decode("utf-8", errors="replace") or "对端报告错误"


class DpuartSender(TransferSession):
    """DPUART 发送一个或多个文件；支持暂停后断开串口、重新连接后继续。

    ``path`` 保持单文件兼容；传 ``paths`` 可按列表顺序在同一个会话里连续上传。
    """

    name = "DPUART 发送"
    supports_pause = True

    def __init__(
        self,
        stream: ByteStream,
        path: Optional[str] = None,
        packet_size: int = DEFAULT_PACKET_SIZE,
        start_timeout: float = 600.0,
        ack_timeout: float = 5.0,
        progress: Optional[ProgressCallback] = None,
        cancel: Optional[threading.Event] = None,
        session_id: Optional[int] = None,
        paths: Optional[list[str]] = None,
        names: Optional[dict[str, str]] = None,
    ) -> None:
        super().__init__(stream, progress, cancel)
        self._remote_names: dict[str, str] = {}
        for value_path, value_name in (names or {}).items():
            key = file_key(str(value_path))
            name = str(value_name).strip()
            if name:
                self._remote_names[key] = name
        selected = list(paths) if paths is not None else ([path] if path else [])
        self.paths = [p for p in selected if os.path.isfile(p)]
        if not self.paths:
            if path and paths is None:
                raise TransferError(f"文件不存在：{path}")
            raise TransferError("没有可发送的文件")
        self.path = self.paths[0]
        self.packet_size = max(MIN_PACKET_SIZE, min(MAX_PACKET_SIZE, int(packet_size)))
        self.start_timeout = max(0.5, float(start_timeout))
        self.ack_timeout = max(0.5, float(ack_timeout))
        self.session_id = (
            int(session_id) & 0xFFFFFFFF if session_id is not None
            else (secrets.randbits(32) or 1)
        )
        self.disconnect_safe = False
        self.frame_errors = 0
        self.on_pause_ready = None
        #: F_START_ACK 表示对端是否支持多会话；None 表示尚未握手。
        self.peer_multi_session: Optional[bool] = None
        #: 是否收到了接收方发来的 F_CANCEL（用于让批量调度器终止整批任务）。
        self.remote_cancelled = False
        self._io = DpuartFrameIO(stream, self.cancel)
        self._seq = 0
        # 高波特率下每次写 2KB；低波特率下缩短单次写入，避免串口
        # write_timeout（5 秒）还没写完就超时。
        baudrate = 0
        config = getattr(stream, "config", None)
        if config is not None:
            try:
                baudrate = int(getattr(config, "baudrate", 0) or 0)
            except (TypeError, ValueError):
                baudrate = 0
        if baudrate > 0:
            self._write_chunk = max(16, min(2048, baudrate // 5))
        else:
            self._write_chunk = 2048

    # ------------------------------------------------------------------
    # 基础收发
    # ------------------------------------------------------------------
    def _stream_is_open(self) -> bool:
        value = getattr(self.stream, "is_open", True)
        return bool(value() if callable(value) else value)

    def _write_frame(
        self,
        ftype: int,
        seq: int = 0,
        value: int = 0,
        payload: bytes = b"",
    ) -> None:
        wire = encode_frame(ftype, self.session_id, seq, value, payload)
        for offset in range(0, len(wire), self._write_chunk):
            self.stream.write(wire[offset:offset + self._write_chunk])

    def _read_frame(self, timeout: float) -> Optional[Frame]:
        return self._io.read_frame(timeout)

    def _notify_pause_ready(self, ready: bool) -> None:
        callback = self.on_pause_ready
        if callback is not None:
            try:
                callback(ready)
            except Exception:
                pass

    def _remote_name(self, path: str) -> str:
        """发送给接收端的文件名：优先使用别名，否则使用原文件名。"""
        return self._remote_names.get(file_key(path)) or os.path.basename(path)

    def set_remote_name(self, path: str, name: str) -> None:
        """更新某个文件在接收端使用的文件名；空名字恢复原文件名。"""
        key = file_key(path)
        text = str(name).strip()
        if text:
            self._remote_names[key] = text
        else:
            self._remote_names.pop(key, None)

    def _best_effort_cancel(self) -> None:
        if not self._stream_is_open():
            return
        try:
            self._write_frame(F_CANCEL)
        except Exception:
            pass

    # ------------------------------------------------------------------
    # 主流程
    # ------------------------------------------------------------------
    def run(self) -> TransferResult:
        try:
            sizes = [os.path.getsize(path) for path in self.paths]
        except OSError as exc:
            raise TransferError(f"无法读取文件：{exc}") from exc
        total = sum(sizes)
        count = len(self.paths)
        try:
            for index, (path, size) in enumerate(zip(self.paths, sizes), start=1):
                self._check_cancel()
                try:
                    digest = _sha256_file(path)
                except OSError as exc:
                    raise TransferError(f"无法读取文件：{exc}") from exc
                remote_name = self._remote_name(path)
                reporter = ProgressReporter(
                    self.progress, size, remote_name,
                    index=index, count=count,
                )
                reporter.update(
                    0,
                    "等待 DPUART 接收方…" if index == 1 else f"准备发送第 {index} 个文件…",
                    force=True,
                )
                self._start_handshake(path, size, digest, remote_name)
                offset = 0
                try:
                    with open(path, "rb") as fh:
                        while True:
                            while offset < size:
                                self._check_cancel()
                                if self.paused:
                                    offset = self._pause_and_resume(reporter, offset, size)
                                    continue
                                offset = self._send_until_acknowledged(
                                    fh, reporter, offset, size
                                )
                            resume_offset = self._finish_file(
                                reporter, size, more=(index < count)
                            )
                            if resume_offset is None:
                                break
                            offset = resume_offset
                except OSError as exc:
                    raise TransferError(f"无法读取文件：{exc}") from exc
                reporter.update(size, "完成", force=True)
            self.disconnect_safe = False
            self._notify_pause_ready(False)
            return TransferResult(
                list(self.paths),
                total,
                f"DPUART 发送完成：{count} 个文件，{human_size(total)}",
                frame_errors=self.frame_errors,
            )
        except TransferCancelled:
            self.disconnect_safe = False
            self._notify_pause_ready(False)
            self._best_effort_cancel()
            raise
        except BaseException:
            self.disconnect_safe = False
            self._notify_pause_ready(False)
            self._best_effort_cancel()
            raise

    # ------------------------------------------------------------------
    # 握手
    # ------------------------------------------------------------------
    def _start_handshake(
        self,
        path: str,
        size: int,
        digest: str,
        remote_name: Optional[str] = None,
    ) -> None:
        payload = _start_payload(path, digest, remote_name)
        deadline = time.monotonic() + self.start_timeout
        next_send = 0.0
        while time.monotonic() < deadline:
            self._check_cancel()
            now = time.monotonic()
            if now >= next_send:
                self._write_frame(
                    F_START, seq=self.packet_size, value=size, payload=payload
                )
                next_send = now + 0.5
            try:
                frame = self._read_frame(0.2)
            except DpuartFrameError:
                self.frame_errors += 1
                continue
            if frame is None or frame.session != self.session_id:
                continue
            if frame.ftype == F_START_ACK:
                self.peer_multi_session = bool(frame.seq & MULTI_SESSION_ACK)
                return
            if frame.ftype == F_CANCEL:
                self.remote_cancelled = True
                raise TransferCancelled("接收方取消了传输")
            if frame.ftype == F_ERROR:
                raise TransferError(_error_text(frame))
        raise TransferTimeout(
            "等待 DPUART 接收方就绪超时。\n"
            "请确认对端已连接并开启自动接收，或在“传输”菜单点“接收 DPUART…”。"
        )

    # ------------------------------------------------------------------
    # 数据
    # ------------------------------------------------------------------
    def _send_until_acknowledged(
        self,
        fh,
        reporter: ProgressReporter,
        offset: int,
        size: int,
    ) -> int:
        for _attempt in range(1, MAX_RETRIES + 1):
            self._check_cancel()
            if self.paused:
                return offset
            fh.seek(offset)
            chunk = fh.read(min(self.packet_size, size - offset))
            if not chunk:
                raise TransferError("读取文件时意外到达文件末尾")
            self._seq = (self._seq + 1) & 0xFFFFFFFF
            seq = self._seq
            self._write_frame(F_DATA, seq=seq, value=offset, payload=chunk)
            deadline = time.monotonic() + self.ack_timeout
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                try:
                    frame = self._read_frame(min(0.25, remaining))
                except DpuartFrameError:
                    self.frame_errors += 1
                    # 确认帧损坏，立即重发
                    break
                if frame is None:
                    continue
                if frame.session != self.session_id:
                    continue
                if frame.ftype == F_ACK:
                    ack = min(frame.value, size)
                    if ack > offset:
                        # 接收方可能只确认到包中间（异常实现）；以它为准
                        ack = min(ack, offset + len(chunk))
                        reporter.update(ack, "发送中")
                        return ack
                elif frame.ftype == F_NAK:
                    offset = min(frame.value, size)
                    # 采用接收方期望的位置重发
                    break
                elif frame.ftype == F_ERROR:
                    raise TransferError(_error_text(frame))
                elif frame.ftype == F_CANCEL:
                    self.remote_cancelled = True
                    raise TransferCancelled("接收方取消了传输")
        raise TransferTimeout("发送数据超时：接收方未确认数据包")

    # ------------------------------------------------------------------
    # 暂停 / 继续
    # ------------------------------------------------------------------
    def _pause_and_resume(
        self,
        reporter: ProgressReporter,
        offset: int,
        size: int,
    ) -> int:
        # 发送 PAUSE，等待接收方确认。收到确认前不进入“可安全断开”状态。
        next_send = 0.0
        while True:
            self._check_cancel()
            now = time.monotonic()
            if now >= next_send:
                self._write_frame(F_PAUSE, value=offset)
                next_send = now + 0.5
            try:
                frame = self._read_frame(0.2)
            except DpuartFrameError:
                self.frame_errors += 1
                continue
            if frame is None or frame.session != self.session_id:
                continue
            if frame.ftype == F_PAUSE_ACK:
                offset = min(frame.value, size)
                break
            if frame.ftype == F_ERROR:
                raise TransferError(_error_text(frame))
            if frame.ftype == F_CANCEL:
                self.remote_cancelled = True
                raise TransferCancelled("接收方取消了传输")
        self.disconnect_safe = True
        self._notify_pause_ready(True)
        reporter.update(offset, "已暂停（可断开串口；点“继续”恢复）", force=True)
        # 暂停态不读写串口，因此串口可以真正关闭或被拔掉。
        while self.paused:
            self._check_cancel()
            time.sleep(0.05)
        offset = self._resume_handshake(reporter, offset, size)
        self.disconnect_safe = False
        self._notify_pause_ready(False)
        return offset

    def _resume_handshake(
        self,
        reporter: ProgressReporter,
        offset: int,
        size: int,
    ) -> int:
        next_send = 0.0
        next_note = 0.0
        while True:
            self._check_cancel()
            if not self._stream_is_open():
                now = time.monotonic()
                if now >= next_note:
                    reporter.update(offset, "已暂停；等待重新连接串口…", force=True)
                    next_note = now + 0.5
                time.sleep(0.1)
                continue
            now = time.monotonic()
            if now >= next_send:
                try:
                    self._write_frame(F_RESUME, value=offset)
                except OSError as exc:
                    # 发送瞬间端口被关闭：保持暂停，等待重新打开
                    if not self._stream_is_open():
                        time.sleep(0.1)
                        continue
                    raise TransferError(f"串口写入失败：{exc}") from exc
                next_send = now + 0.5
            try:
                frame = self._read_frame(0.2)
            except DpuartFrameError:
                self.frame_errors += 1
                continue
            if frame is None or frame.session != self.session_id:
                continue
            if frame.ftype == F_RESUME_ACK:
                offset = max(0, min(frame.value, size))
                reporter.update(offset, "继续发送…", force=True)
                return offset
            if frame.ftype == F_ERROR:
                raise TransferError(_error_text(frame))
            if frame.ftype == F_CANCEL:
                self.remote_cancelled = True
                raise TransferCancelled("接收方取消了传输")

    # ------------------------------------------------------------------
    # 文件结束
    # ------------------------------------------------------------------
    def _finish_file(
        self, reporter: ProgressReporter, size: int, more: bool = False
    ) -> Optional[int]:
        for _attempt in range(1, MAX_RETRIES + 1):
            self._check_cancel()
            # seq=1 表示后面还有文件；seq=0 表示这是最后一个（兼容旧单文件接收端）
            self._write_frame(F_END, seq=1 if more else 0, value=size)
            deadline = time.monotonic() + self.ack_timeout
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                try:
                    frame = self._read_frame(min(0.25, remaining))
                except DpuartFrameError:
                    self.frame_errors += 1
                    break
                if frame is None:
                    continue
                if frame.session != self.session_id:
                    continue
                if frame.ftype == F_DONE:
                    return None
                if frame.ftype == F_NAK:
                    offset = min(frame.value, size)
                    if offset < size:
                        return offset
                    continue
                if frame.ftype == F_ERROR:
                    raise TransferError(_error_text(frame))
                if frame.ftype == F_CANCEL:
                    self.remote_cancelled = True
                    raise TransferCancelled("接收方取消了传输")
        raise TransferTimeout("等待接收方确认文件完成超时")


class DpuartReceiver(TransferSession):
    """DPUART 接收一个或多个文件，可被发送方的 PAUSE 帧暂停，断开重连后继续。"""

    name = "DPUART 接收"
    destination_mutable = True

    def __init__(
        self,
        stream: ByteStream,
        directory: str,
        progress: Optional[ProgressCallback] = None,
        cancel: Optional[threading.Event] = None,
        overwrite: bool = False,
        start_timeout: float = 600.0,
    ) -> None:
        super().__init__(stream, progress, cancel)
        self.directory = directory
        self.overwrite = overwrite
        self.start_timeout = max(0.0, float(start_timeout))
        self.disconnect_safe = False
        self.frame_errors = 0
        self.on_pause_ready = None
        self._io = DpuartFrameIO(stream, self.cancel)

    def _send(self, session: int, ftype: int, seq: int = 0, value: int = 0,
              payload: bytes = b"") -> None:
        wire = encode_frame(ftype, session, seq, value, payload)
        self.stream.write(wire)

    def _send_error(self, session: int, message: str) -> None:
        try:
            self._send(session, F_ERROR, payload=message.encode("utf-8", errors="replace"))
        except Exception:
            pass

    def _notify_pause_ready(self, ready: bool) -> None:
        callback = self.on_pause_ready
        if callback is not None:
            try:
                callback(ready)
            except Exception:
                pass

    @staticmethod
    def _cleanup(fh, tmp: Optional[str]) -> None:
        if fh is not None:
            try:
                fh.close()
            except Exception:
                pass
        if tmp:
            try:
                os.remove(tmp)
            except OSError:
                pass

    def _open_file(self, frame: Frame, reporter: ProgressReporter, index: int):
        """处理 START 元数据并创建临时文件；失败时回 ERROR 并返回 None。"""
        try:
            name, digest = _parse_start_payload(frame.payload)
        except ValueError as exc:
            self._send_error(frame.session, str(exc))
            return None
        name = safe_filename(name)
        final_path = os.path.join(self.directory, name)
        if os.path.exists(final_path) and not self.overwrite:
            final_path = unique_path(self.directory, name)
        tmp_path = final_path + ".part"
        try:
            file_handle = open(tmp_path, "wb")
        except OSError as exc:
            self._send_error(frame.session, f"无法创建文件：{exc}")
            return None
        size = int(frame.value)
        reporter.filename = os.path.basename(final_path)
        reporter.total = size
        reporter.index = index
        reporter.count = 1
        reporter.update(0, "接收中", force=True)
        return final_path, tmp_path, file_handle, size, digest

    def run(self) -> TransferResult:
        os.makedirs(self.directory, exist_ok=True)
        reporter = ProgressReporter(self.progress, 0, "")
        reporter.update(0, "等待 DPUART 发送方…", force=True)
        session: Optional[int] = None
        phase = "idle"  # idle / receiving / paused / between
        final_path: Optional[str] = None
        tmp_path: Optional[str] = None
        file_handle = None
        expected_size = 0
        expected_digest = ""
        hasher = None
        received = 0
        last_completed_size = 0
        saved_files: list[str] = []
        total_bytes = 0
        start_wait = time.monotonic()
        try:
            while True:
                self._check_cancel()
                if phase == "idle":
                    if self.start_timeout and time.monotonic() - start_wait > self.start_timeout:
                        raise TransferTimeout(
                            "等待 DPUART 发送方超时。\n"
                            "请在对端点击“发送 DPUART…”。"
                        )
                    try:
                        frame = self._io.read_frame(0.2)
                    except DpuartFrameError:
                        continue
                    if frame is None or frame.ftype != F_START:
                        continue
                    opened = self._open_file(frame, reporter, 1)
                    if opened is None:
                        continue
                    (final_path, tmp_path, file_handle,
                     expected_size, expected_digest) = opened
                    session = frame.session
                    hasher = hashlib.sha256()
                    received = 0
                    phase = "receiving"
                    self._send(session, F_START_ACK)
                    continue

                if phase == "between":
                    try:
                        frame = self._io.read_frame(0.2)
                    except DpuartFrameError:
                        self.frame_errors += 1
                        continue
                    if frame is None or frame.session != session:
                        continue
                    if frame.ftype == F_START:
                        opened = self._open_file(frame, reporter, len(saved_files) + 1)
                        if opened is None:
                            continue
                        (final_path, tmp_path, file_handle,
                         expected_size, expected_digest) = opened
                        hasher = hashlib.sha256()
                        received = 0
                        phase = "receiving"
                        self._send(session, F_START_ACK)
                    elif frame.ftype == F_END:
                        # 上一文件的 DONE 丢失时发送方会重发 END，重新确认
                        self._send(session, F_DONE, value=last_completed_size)
                    elif frame.ftype == F_CANCEL:
                        raise TransferCancelled("发送方取消了传输")
                    elif frame.ftype == F_ERROR:
                        raise TransferError(_error_text(frame))
                    continue

                if phase == "paused":
                    try:
                        frame = self._io.read_frame(0.2)
                    except DpuartFrameError:
                        self.frame_errors += 1
                        continue
                    if frame is None or frame.session != session:
                        continue
                    if frame.ftype == F_RESUME:
                        self._send(session, F_RESUME_ACK, value=received)
                        phase = "receiving"
                        self.disconnect_safe = False
                        self._notify_pause_ready(False)
                        reporter.update(received, "继续接收…", force=True)
                    elif frame.ftype == F_PAUSE:
                        self._send(session, F_PAUSE_ACK, value=received)
                    elif frame.ftype == F_CANCEL:
                        raise TransferCancelled("发送方取消了传输")
                    elif frame.ftype == F_ERROR:
                        raise TransferError(_error_text(frame))
                    continue

                # phase == "receiving"：正常接收当前文件的数据
                try:
                    frame = self._io.read_frame(0.2)
                except DpuartFrameError:
                    self.frame_errors += 1
                    self._send(session, F_NAK, value=received)
                    continue
                if frame is None or frame.session != session:
                    continue
                if frame.ftype == F_DATA:
                    if frame.value == received:
                        payload = frame.payload
                        if received + len(payload) > expected_size:
                            self._send(session, F_NAK, value=received)
                            continue
                        try:
                            file_handle.write(payload)
                        except OSError as exc:
                            self._send_error(session, f"写入文件失败：{exc}")
                            raise TransferError(f"写入文件失败：{exc}") from exc
                        hasher.update(payload)
                        received += len(payload)
                        reporter.update(received, "接收中")
                        self._send(session, F_ACK, seq=frame.seq, value=received)
                    elif frame.value < received:
                        # 重发的旧数据：只确认当前位置，不重复写入
                        self._send(session, F_ACK, seq=frame.seq, value=received)
                    else:
                        self._send(session, F_NAK, value=received)
                elif frame.ftype == F_START:
                    # START_ACK 丢失时发送方会重发 START；不要重建文件
                    self._send(session, F_START_ACK)
                elif frame.ftype == F_PAUSE:
                    try:
                        file_handle.flush()
                    except OSError as exc:
                        self._send_error(session, f"写入文件失败：{exc}")
                        raise TransferError(f"写入文件失败：{exc}") from exc
                    self._send(session, F_PAUSE_ACK, value=received)
                    phase = "paused"
                    self.disconnect_safe = True
                    self._notify_pause_ready(True)
                    reporter.update(received, "已暂停（等待发送方继续）", force=True)
                elif frame.ftype == F_RESUME:
                    self._send(session, F_RESUME_ACK, value=received)
                elif frame.ftype == F_END:
                    if frame.value != expected_size or received != expected_size:
                        self._send(session, F_NAK, value=received)
                        continue
                    if hasher.hexdigest() != expected_digest:
                        self._send_error(session, "文件 SHA-256 校验失败")
                        raise TransferError("文件 SHA-256 校验失败")
                    try:
                        file_handle.flush()
                        file_handle.close()
                    except OSError as exc:
                        self._send_error(session, f"写入文件失败：{exc}")
                        raise TransferError(f"写入文件失败：{exc}") from exc
                    file_handle = None
                    try:
                        os.replace(tmp_path, final_path)
                    except OSError as exc:
                        self._send_error(session, f"保存文件失败：{exc}")
                        raise TransferError(f"保存文件失败：{exc}") from exc
                    self._send(session, F_DONE, value=expected_size)
                    last_completed_size = expected_size
                    saved_files.append(final_path)
                    total_bytes += received
                    reporter.update(received, "完成", force=True)
                    self.disconnect_safe = False
                    self._notify_pause_ready(False)
                    more = bool(frame.seq)
                    # 清理当前文件状态，准备接收下一个文件
                    final_path = None
                    tmp_path = None
                    hasher = None
                    expected_size = 0
                    expected_digest = ""
                    received = 0
                    if not more:
                        return TransferResult(
                            saved_files,
                            total_bytes,
                            f"DPUART 接收完成：{len(saved_files)} 个文件，"
                            f"{human_size(total_bytes)}",
                            frame_errors=self.frame_errors,
                        )
                    phase = "between"
                elif frame.ftype == F_CANCEL:
                    raise TransferCancelled("发送方取消了传输")
                elif frame.ftype == F_ERROR:
                    raise TransferError(_error_text(frame))
                # 其它帧（旧 ACK、重复帧等）忽略
        except TransferCancelled:
            if session is not None and getattr(self.stream, "is_open", True):
                try:
                    self._send(session, F_CANCEL)
                except Exception:
                    pass
            self._cleanup(file_handle, tmp_path)
            self.disconnect_safe = False
            self._notify_pause_ready(False)
            raise
        except BaseException:
            if session is not None and getattr(self.stream, "is_open", True):
                try:
                    self._send(session, F_ERROR, payload=b"receiver error")
                except Exception:
                    pass
            self._cleanup(file_handle, tmp_path)
            self.disconnect_safe = False
            self._notify_pause_ready(False)
            raise
