"""XMODEM / XMODEM-CRC 发送与接收。"""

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
    checksum8,
    human_size,
    read_byte,
    read_exact,
    unique_path,
)
from .base import TransferSession

SOH = 0x01
STX = 0x02
EOT = 0x04
ACK = 0x06
NAK = 0x15
CAN = 0x18
CRC_REQ = 0x43  # 'C'
SUB = 0x1A

MAX_RETRIES = 10
START_TIMEOUT = 120.0
BLOCK_TIMEOUT = 15.0


def _packet(block_no: int, data: bytes, use_crc: bool) -> bytes:
    block_no &= 0xFF
    header = bytes([SOH if len(data) == 128 else STX, block_no, 0xFF - block_no])
    if use_crc:
        crc = crc16(data)
        tail = bytes([(crc >> 8) & 0xFF, crc & 0xFF])
    else:
        tail = bytes([checksum8(data)])
    return header + data + tail


def _read_byte_or_timeout(
    stream: ByteStream,
    timeout: float,
    cancel: Optional[threading.Event],
    context: str,
) -> int:
    value = read_byte(stream, timeout, cancel)
    if value is None:
        raise TransferTimeout(f"{context}超时")
    return value


def _cancel_line(stream: ByteStream, count: int = 5) -> None:
    try:
        stream.write(bytes([CAN]) * count)
    except Exception:
        pass


def pause_keepalive_packet(
    stream: ByteStream,
    packet: bytes,
    last_sent: Optional[float],
    interval: float,
    cancel: threading.Event,
) -> float:
    """暂停期间给 XMODEM/YMODEM 对端保活。

    先排空对端的 NAK/ACK 等单字节应答（避免继续后读到过期的 NAK），
    再按间隔重发最后一次已确认的数据包。对端收到重复包只会重新确认，
    不会重复写入，因此进度保持在暂停点。返回最近一次保活的时间。
    """
    now = time.monotonic()
    if last_sent is None:
        last_sent = now
    while True:
        value = read_byte(stream, 0.02, cancel)
        if value is None:
            break
        if value == CAN:
            raise TransferCancelled("接收方取消了传输")
    if now - last_sent >= interval:
        stream.write(packet)
        last_sent = time.monotonic()
    return last_sent


def drain_control_bytes(
    stream: ByteStream,
    cancel: threading.Event,
    quiet: float = 0.15,
    limit: float = 1.0,
) -> None:
    """继续传输前吃掉暂停期间排队/在途的单字节应答。

    XMODEM/YMODEM 的 ACK 不带块号，若把暂停时重发旧块产生的 ACK 当成
    下一块的 ACK，就会跳块导致对端报块序号错误。这里等到空闲一小段
    时间再继续。
    """
    started = time.monotonic()
    deadline = started + quiet
    while True:
        now = time.monotonic()
        if now >= deadline or now - started >= limit:
            return
        value = read_byte(stream, min(0.02, max(0.0, deadline - now)), cancel)
        if value is None:
            continue
        if value == CAN:
            raise TransferCancelled("接收方取消了传输")
        deadline = time.monotonic() + quiet


class XmodemSender(TransferSession):
    """发送单个文件。默认 128 字节块；1K 模式使用 STX。"""

    name = "XMODEM 发送"
    supports_pause = True

    def __init__(
        self,
        stream: ByteStream,
        path: str,
        progress: Optional[ProgressCallback] = None,
        cancel: Optional[threading.Event] = None,
        block_size: int = 128,
        use_crc: Optional[bool] = None,
        start_timeout: float = START_TIMEOUT,
    ) -> None:
        super().__init__(stream, progress, cancel)
        self.path = path
        self.block_size = 1024 if int(block_size) >= 1024 else 128
        self.use_crc = use_crc
        self.start_timeout = start_timeout
        self._last_packet: Optional[bytes] = None
        self._pause_keepalive_at: Optional[float] = None

    def run(self) -> TransferResult:
        try:
            size = os.path.getsize(self.path)
        except OSError as exc:
            raise TransferError(f"无法读取文件：{exc}") from exc
        name = os.path.basename(self.path)
        reporter = ProgressReporter(self.progress, size, name)
        use_crc = True
        if self.use_crc is None:
            use_crc = self._wait_start()
        else:
            use_crc = bool(self.use_crc)
            self._wait_start(expected=use_crc)
        reporter.update(0, "等待接收方…", force=True)
        sent = 0
        self._check_cancel()
        with open(self.path, "rb") as fh:
            block_no = 1
            while True:
                self._check_cancel()
                chunk = fh.read(self.block_size)
                if not chunk:
                    break
                if len(chunk) < self.block_size:
                    chunk += bytes([SUB]) * (self.block_size - len(chunk))
                packet = _packet(block_no, chunk, use_crc)
                self._send_block(packet, block_no)
                self._last_packet = packet
                sent += min(self.block_size, max(0, size - sent))
                sent = min(sent, size)
                reporter.update(sent, "发送中")
                block_no = (block_no + 1) & 0xFF
                # 在一个数据块被确认后检查暂停；对端等待下一块时会重发 NAK，
                # 暂停期间用重复包应答，保持会话不断。
                self._pause_keepalive_at = None
                if self._wait_if_paused(self._pause_tick):
                    drain_control_bytes(self.stream, self.cancel)
        self._send_eot()
        reporter.update(size, "完成", force=True)
        return TransferResult([self.path], size, f"XMODEM 发送完成：{human_size(size)}")

    def _wait_start(self, expected: Optional[bool] = None) -> bool:
        reporter = ProgressReporter(self.progress, 0, os.path.basename(self.path))
        reporter.update(0, "等待接收方发送 C / NAK…", force=True)
        deadline = time.monotonic() + self.start_timeout
        saw_crc = None
        while time.monotonic() < deadline:
            self._check_cancel()
            value = read_byte(self.stream, 0.25, self.cancel)
            if value is None:
                continue
            if value == CRC_REQ:
                if expected is None or expected is True:
                    return True
                saw_crc = True
            elif value == NAK:
                if expected is None or expected is False:
                    return False
                saw_crc = False
            elif value == CAN:
                raise TransferCancelled("接收方取消了传输")
        raise TransferTimeout("等待接收方开始 XMODEM 超时（请确认对端已进入接收状态）")

    def _send_block(self, packet: bytes, block_no: int) -> None:
        for attempt in range(1, MAX_RETRIES + 1):
            self._check_cancel()
            self.stream.write(packet)
            response = self._wait_ack(BLOCK_TIMEOUT)
            if response == "ACK":
                return
            if response == "CANCEL":
                raise TransferCancelled("接收方取消了传输")
            if attempt == MAX_RETRIES:
                _cancel_line(self.stream)
                raise TransferError(f"块 {block_no} 重试 {MAX_RETRIES} 次仍失败")
            time.sleep(0.2)

    def _wait_ack(self, timeout: float) -> str:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self._check_cancel()
            value = read_byte(self.stream, min(0.25, max(0.0, deadline - time.monotonic())), self.cancel)
            if value is None:
                continue
            if value == ACK:
                return "ACK"
            if value in (NAK, CRC_REQ):
                return "NAK"
            if value == CAN:
                # 连续多个 CAN 才认定取消
                extra = 0
                while extra < 2:
                    nxt = read_byte(self.stream, 0.1, self.cancel)
                    if nxt == CAN:
                        extra += 1
                    elif nxt is None:
                        break
                return "CANCEL"
        raise TransferTimeout("等待接收方 ACK 超时")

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

    def _send_eot(self) -> None:
        for attempt in range(1, MAX_RETRIES + 1):
            self._check_cancel()
            self.stream.write(bytes([EOT]))
            try:
                result = self._wait_ack(BLOCK_TIMEOUT)
            except TransferTimeout:
                result = "NAK"
            if result == "ACK":
                return
            if result == "CANCEL":
                raise TransferCancelled("接收方取消了传输")
        raise TransferError("发送 EOT 后未收到 ACK")


class XmodemReceiver(TransferSession):
    """接收一个文件（XMODEM 不携带文件名与大小）。"""

    name = "XMODEM 接收"

    def __init__(
        self,
        stream: ByteStream,
        directory: str,
        filename: str = "xmodem_received.bin",
        progress: Optional[ProgressCallback] = None,
        cancel: Optional[threading.Event] = None,
        overwrite: bool = False,
        start_timeout: float = START_TIMEOUT,
    ) -> None:
        super().__init__(stream, progress, cancel)
        self.directory = directory
        self.filename = filename
        self.overwrite = overwrite
        self.start_timeout = start_timeout

    def run(self) -> TransferResult:
        os.makedirs(self.directory, exist_ok=True)
        path = os.path.join(self.directory, self.filename)
        if os.path.exists(path) and not self.overwrite:
            path = unique_path(self.directory, self.filename)
        reporter = ProgressReporter(self.progress, 0, os.path.basename(path))
        reporter.update(0, "等待发送方…", force=True)
        self._send_start()
        received = 0
        expected = 1
        errors = 0
        tmp_path = path + ".part"
        try:
            with open(tmp_path, "wb") as fh:
                while True:
                    self._check_cancel()
                    header = self._wait_header()
                    if header is None:
                        errors += 1
                        if errors > MAX_RETRIES:
                            raise TransferTimeout("等待数据块超时，接收失败")
                        self.stream.write(bytes([NAK]))
                        continue
                    if header == EOT:
                        self.stream.write(bytes([ACK]))
                        break
                    if header == CAN:
                        raise TransferCancelled("发送方取消了传输")
                    if header not in (SOH, STX):
                        self.stream.write(bytes([NAK]))
                        continue
                    block_size = 128 if header == SOH else 1024
                    packet = self._read_packet(block_size)
                    block_no, data, valid = packet
                    if not valid:
                        errors += 1
                        if errors > MAX_RETRIES:
                            _cancel_line(self.stream)
                            raise ProtocolError("数据块校验失败次数过多")
                        self.stream.write(bytes([NAK]))
                        continue
                    errors = 0
                    if block_no == expected:
                        fh.write(data)
                        received += len(data)
                        expected = (expected + 1) & 0xFF
                        reporter.update(received, "接收中")
                        self.stream.write(bytes([ACK]))
                    elif block_no == ((expected - 1) & 0xFF):
                        # 重复块：可能 ACK 丢失，重发 ACK 但不写入
                        self.stream.write(bytes([ACK]))
                    else:
                        _cancel_line(self.stream)
                        raise ProtocolError(
                            f"块序号错误：期望 {expected}，收到 {block_no}"
                        )
            os.replace(tmp_path, path)
        except BaseException:
            try:
                os.remove(tmp_path)
            except OSError:
                pass
            raise
        reporter.update(received, "完成", force=True)
        return TransferResult([path], received, f"XMODEM 接收完成：{human_size(received)}")

    def _send_start(self) -> None:
        deadline = time.monotonic() + self.start_timeout
        while time.monotonic() < deadline:
            self._check_cancel()
            self.stream.write(bytes([CRC_REQ]))
            value = read_byte(self.stream, 3.0, self.cancel)
            if value is None:
                continue
            if value in (SOH, STX):
                self._pushback_header = value
                return
            if value == CAN:
                raise TransferCancelled("发送方取消了传输")
            if value == EOT:
                raise TransferError("发送方没有文件可发送")
        raise TransferTimeout("等待发送方开始 XMODEM 超时")

    def _wait_header(self) -> Optional[int]:
        if getattr(self, "_pushback_header", None) is not None:
            value = self._pushback_header
            self._pushback_header = None
            return value
        return read_byte(self.stream, BLOCK_TIMEOUT, self.cancel)

    def _read_packet(self, block_size: int) -> tuple[int, bytes, bool]:
        block_no = _read_byte_or_timeout(self.stream, BLOCK_TIMEOUT, self.cancel, "读取块号")
        complement = _read_byte_or_timeout(self.stream, BLOCK_TIMEOUT, self.cancel, "读取块号反码")
        data = read_exact(self.stream, block_size, BLOCK_TIMEOUT, self.cancel)
        if (block_no ^ complement) != 0xFF:
            # 尽量把剩余的校验字节读掉
            try:
                read_exact(self.stream, 2 if block_size == 128 else 2, 1.0, self.cancel)
            except TransferError:
                pass
            return block_no, b"", False
        try:
            crc_bytes = read_exact(self.stream, 2, BLOCK_TIMEOUT, self.cancel)
        except TransferTimeout:
            return block_no, b"", False
        crc_value = (crc_bytes[0] << 8) | crc_bytes[1]
        valid = crc16(data) == crc_value
        return block_no, data, valid
