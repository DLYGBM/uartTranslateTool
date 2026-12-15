"""YMODEM（批量，CRC16，1K 数据块）发送与接收。"""

from __future__ import annotations

import os
import threading
import time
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
    crc16,
    human_size,
    read_byte,
    read_exact,
    safe_filename,
    unique_path,
)
from .base import TransferSession
from .xmodem import (
    ACK,
    CAN,
    CRC_REQ,
    EOT,
    NAK,
    SOH,
    SUB,
    MAX_RETRIES,
    BLOCK_TIMEOUT,
    drain_control_bytes,
    pause_keepalive_packet,
)


def _make_packet(block_no: int, data: bytes) -> bytes:
    block_no &= 0xFF
    header = bytes([SOH if len(data) == 128 else 0x02, block_no, 0xFF - block_no])
    crc = crc16(data)
    return header + data + bytes([(crc >> 8) & 0xFF, crc & 0xFF])


def _wait_ack(stream: ByteStream, timeout: float, cancel: threading.Event) -> str:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cancel.is_set():
            raise TransferCancelled("传输已取消")
        value = read_byte(stream, min(0.25, max(0.0, deadline - time.monotonic())), cancel)
        if value is None:
            continue
        if value == ACK:
            return "ACK"
        if value == CAN:
            raise TransferCancelled("对端取消了传输")
        if value in (NAK, CRC_REQ):
            return "NAK"
    raise TransferTimeout("等待 ACK 超时")


def _wait_char(stream: ByteStream, wanted: int, timeout: float, cancel: threading.Event,
               context: str) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cancel.is_set():
            raise TransferCancelled("传输已取消")
        value = read_byte(stream, min(0.25, max(0.0, deadline - time.monotonic())), cancel)
        if value is None:
            continue
        if value == wanted:
            return
        if value == CAN:
            raise TransferCancelled("对端取消了传输")
    raise TransferTimeout(context)


class YmodemSender(TransferSession):
    name = "YMODEM 发送"
    supports_pause = True

    def __init__(
        self,
        stream: ByteStream,
        paths: list[str],
        progress: Optional[ProgressCallback] = None,
        cancel: Optional[threading.Event] = None,
        start_timeout: float = 120.0,
    ) -> None:
        super().__init__(stream, progress, cancel)
        self.paths = [p for p in paths if os.path.isfile(p)]
        self.start_timeout = start_timeout
        self._last_packet: Optional[bytes] = None
        self._pause_keepalive_at: Optional[float] = None
        if not self.paths:
            raise TransferError("没有可发送的文件")

    def run(self) -> TransferResult:
        sizes = [os.path.getsize(p) for p in self.paths]
        total = sum(sizes)
        reporter = ProgressReporter(self.progress, total, os.path.basename(self.paths[0]),
                                    index=1, count=len(self.paths))
        reporter.update(0, "等待接收方发送 C…", force=True)
        _wait_char(self.stream, CRC_REQ, self.start_timeout, self.cancel,
                   "等待接收方开始 YMODEM 超时")
        sent_total = 0
        for index, (path, size) in enumerate(zip(self.paths, sizes), start=1):
            self._check_cancel()
            reporter.filename = os.path.basename(path)
            reporter.index = index
            reporter.count = len(self.paths)
            reporter.update(sent_total, f"发送 {os.path.basename(path)}", force=True)
            self._send_file_header(path, size)
            sent_file = self._send_file_data(path, size, reporter, sent_total)
            sent_total += sent_file
        # 结束批次：空文件头（_send_header_block 已等待 ACK）
        self._send_header_block(b"")
        reporter.update(total, "完成", force=True)
        return TransferResult(list(self.paths), total,
                              f"YMODEM 发送完成：{len(self.paths)} 个文件，{human_size(total)}")

    def _send_file_header(self, path: str, size: int) -> None:
        name = os.path.basename(path)
        mtime = int(os.path.getmtime(path))
        info = f"{name}\0{size} {mtime:o} 100644 0 0\0".encode("utf-8", errors="replace")
        self._send_header_block(info)

    def _send_header_block(self, info: bytes) -> None:
        data = info + bytes([0]) * (128 - len(info)) if len(info) <= 128 else info[:128]
        packet = _make_packet(0, data)
        for attempt in range(1, MAX_RETRIES + 1):
            self._check_cancel()
            self.stream.write(packet)
            try:
                if _wait_ack(self.stream, BLOCK_TIMEOUT, self.cancel) == "ACK":
                    break
            except TransferTimeout:
                pass
            if attempt == MAX_RETRIES:
                raise TransferError("发送 YMODEM 文件头失败")
        else:
            raise TransferError("发送 YMODEM 文件头失败")
        if info:
            _wait_char(self.stream, CRC_REQ, BLOCK_TIMEOUT, self.cancel,
                       "等待接收方发送 C 超时")

    def _send_file_data(self, path: str, size: int, reporter: ProgressReporter,
                        base: int) -> int:
        block_no = 1
        sent = 0
        with open(path, "rb") as fh:
            while True:
                self._check_cancel()
                chunk = fh.read(1024)
                if not chunk:
                    break
                if len(chunk) < 1024:
                    chunk += bytes([SUB]) * (1024 - len(chunk))
                packet = _make_packet(block_no, chunk)
                self._send_data_block(packet, block_no)
                self._last_packet = packet
                sent = min(size, sent + 1024)
                reporter.update(base + sent, "发送中")
                block_no = (block_no + 1) & 0xFF
                # 一个数据块确认后才响应暂停；对端等待下一块时重发 NAK/C，
                # 暂停期间用重复数据块应答，保持会话不断。
                self._pause_keepalive_at = None
                if self._wait_if_paused(self._pause_tick):
                    drain_control_bytes(self.stream, self.cancel)
        for attempt in range(1, MAX_RETRIES + 1):
            self._check_cancel()
            self.stream.write(bytes([EOT]))
            try:
                if _wait_ack(self.stream, BLOCK_TIMEOUT, self.cancel) == "ACK":
                    break
            except TransferTimeout:
                pass
            if attempt == MAX_RETRIES:
                raise TransferError("发送 EOT 后未收到 ACK")
        _wait_char(self.stream, CRC_REQ, BLOCK_TIMEOUT, self.cancel,
                   "等待接收方准备下一个文件超时")
        return sent

    def _send_data_block(self, packet: bytes, block_no: int) -> None:
        for attempt in range(1, MAX_RETRIES + 1):
            self._check_cancel()
            self.stream.write(packet)
            try:
                if _wait_ack(self.stream, BLOCK_TIMEOUT, self.cancel) == "ACK":
                    return
            except TransferTimeout:
                pass
            if attempt == MAX_RETRIES:
                raise TransferError(f"数据块 {block_no} 重试失败")

    def _pause_tick(self) -> None:
        if self._last_packet is None:
            return
        self._pause_keepalive_at = pause_keepalive_packet(
            self.stream,
            self._last_packet,
            self._pause_keepalive_at,
            self.pause_keepalive_interval,
            self.cancel,
        )


class YmodemReceiver(TransferSession):
    name = "YMODEM 接收"
    destination_mutable = True

    def __init__(
        self,
        stream: ByteStream,
        directory: str,
        progress: Optional[ProgressCallback] = None,
        cancel: Optional[threading.Event] = None,
        overwrite: bool = False,
        start_timeout: float = 120.0,
    ) -> None:
        super().__init__(stream, progress, cancel)
        self.directory = directory
        self.overwrite = overwrite
        self.start_timeout = start_timeout
        self._pushback: Optional[int] = None

    def run(self) -> TransferResult:
        os.makedirs(self.directory, exist_ok=True)
        reporter = ProgressReporter(self.progress, 0, "")
        reporter.update(0, "等待发送方…", force=True)
        self._request_start()
        saved: list[str] = []
        total_bytes = 0
        index = 0
        self._send_c()
        while True:
            self._check_cancel()
            header_type = self._wait_header(self.start_timeout)
            if header_type is None:
                raise TransferTimeout("等待 YMODEM 文件头超时")
            if header_type == CAN:
                raise TransferCancelled("发送方取消了传输")
            if header_type != SOH:
                # 忽略杂散字节/空 EOT
                if header_type == EOT:
                    self.stream.write(bytes([ACK]))
                else:
                    self.stream.write(bytes([NAK]))
                continue
            block_no, data, valid = self._read_packet(128)
            if not valid or block_no != 0:
                self.stream.write(bytes([NAK]))
                continue
            name, size = self._parse_header(data)
            self.stream.write(bytes([ACK]))
            if not name:
                break
            index += 1
            path = self._destination(name, size)
            reporter.filename = os.path.basename(path)
            reporter.total = size
            reporter.index = index
            reporter.count = max(index, 1)
            reporter.update(0, "接收中", force=True)
            self.stream.write(bytes([CRC_REQ]))
            received = self._receive_data(path, size, reporter)
            saved.append(path)
            total_bytes += received
            self.stream.write(bytes([ACK]))
            self._send_c()
        return TransferResult(saved, total_bytes,
                              f"YMODEM 接收完成：{len(saved)} 个文件，{human_size(total_bytes)}")

    def _destination(self, name: str, size: int) -> str:
        name = safe_filename(name)
        path = os.path.join(self.directory, name)
        if os.path.exists(path) and not self.overwrite:
            path = unique_path(self.directory, name)
        return path

    def _request_start(self) -> None:
        # 初始的 C 由 run() 发送；这里只做等待，避免重复。
        pass

    def _wait_header(self, timeout: float) -> Optional[int]:
        """等待包头；若暂时没数据，每 3 秒重发一次 C，兼容丢字节。"""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self._pushback is not None:
                value = self._pushback
                self._pushback = None
                return value
            value = read_byte(self.stream, 3.0, self.cancel)
            if value is not None:
                return value
            self._send_c()
        return None

    def _send_c(self) -> None:
        self.stream.write(bytes([CRC_REQ]))

    def _read_header_byte(self, timeout: float) -> Optional[int]:
        if self._pushback is not None:
            value = self._pushback
            self._pushback = None
            return value
        return read_byte(self.stream, timeout, self.cancel)

    def _read_packet(self, block_size: int) -> tuple[int, bytes, bool]:
        block_no = read_byte(self.stream, BLOCK_TIMEOUT, self.cancel)
        complement = read_byte(self.stream, BLOCK_TIMEOUT, self.cancel)
        if block_no is None or complement is None:
            raise TransferTimeout("读取数据块超时")
        data = read_exact(self.stream, block_size, BLOCK_TIMEOUT, self.cancel)
        if (block_no ^ complement) != 0xFF:
            try:
                read_exact(self.stream, 2, 1.0, self.cancel)
            except TransferError:
                pass
            return block_no, b"", False
        crc_bytes = read_exact(self.stream, 2, BLOCK_TIMEOUT, self.cancel)
        crc_value = (crc_bytes[0] << 8) | crc_bytes[1]
        return block_no, data, crc16(data) == crc_value

    def _parse_header(self, data: bytes) -> tuple[str, int]:
        info = data.split(b"\0", 1)[0]
        if not info:
            return "", 0
        name = info.decode("utf-8", errors="replace")
        size = 0
        parts = data.split(b"\0")
        if len(parts) > 1:
            meta = parts[1].decode("ascii", errors="ignore").split()
            if meta:
                try:
                    size = int(meta[0], 10)
                except ValueError:
                    size = 0
        return name, max(0, size)

    def _receive_data(self, path: str, size: int, reporter: ProgressReporter) -> int:
        tmp = path + ".part"
        received = 0
        expected = 1
        errors = 0
        try:
            with open(tmp, "wb") as fh:
                while True:
                    self._check_cancel()
                    header_type = self._read_header_byte(BLOCK_TIMEOUT)
                    if header_type is None:
                        errors += 1
                        if errors > MAX_RETRIES:
                            raise TransferTimeout("接收数据超时")
                        self.stream.write(bytes([NAK]))
                        continue
                    if header_type == EOT:
                        if size and received < size:
                            raise ProtocolError(
                                f"文件不完整：应为 {size} 字节，实际收到 {received} 字节"
                            )
                        if size and received > size:
                            fh.truncate(size)
                        break
                    if header_type == CAN:
                        raise TransferCancelled("发送方取消了传输")
                    if header_type not in (SOH, 0x02):
                        continue
                    block_size = 128 if header_type == SOH else 1024
                    block_no, data, valid = self._read_packet(block_size)
                    if not valid:
                        errors += 1
                        if errors > MAX_RETRIES:
                            raise ProtocolError("数据块校验失败次数过多")
                        self.stream.write(bytes([NAK]))
                        continue
                    errors = 0
                    if block_no == expected:
                        fh.write(data)
                        received += len(data)
                        expected = (expected + 1) & 0xFF
                        reporter.update(min(received, size) if size else received, "接收中")
                        self.stream.write(bytes([ACK]))
                    elif block_no == ((expected - 1) & 0xFF):
                        self.stream.write(bytes([ACK]))
                    else:
                        raise ProtocolError(f"块序号错误：期望 {expected}，收到 {block_no}")
            os.replace(tmp, path)
            return min(received, size) if size else received
        except BaseException:
            try:
                os.remove(tmp)
            except OSError:
                pass
            raise
