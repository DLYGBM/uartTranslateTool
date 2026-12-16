"""ZMODEM 协议实现（发送/接收、自动接收检测、无命令行自动上传）。

设计目标
--------
1. 与标准 ZMODEM（lrzsz 的 sz/rz）保持兼容的帧格式；
2. 两端都运行本软件时，接收端可自动识别 ZRQINIT 并自动进入接收状态，
   发送端点击“启动 Zmodem 上传”即可直接传输，无需在对端敲 rz；
3. 可选“远端启动命令”，供对端是 Linux shell 时自动发送 ``rz -y``。
"""

from __future__ import annotations

import os
import re
import threading
import time
from dataclasses import dataclass
from typing import Optional

from ..common import (
    ByteStream,
    Progress,
    ProgressCallback,
    ProgressReporter,
    ProtocolError,
    TransferCancelled,
    TransferError,
    TransferResult,
    TransferTimeout,
    check_cancel,
    crc16,
    file_key,
    human_size,
    safe_filename,
    unique_path,
)
from .base import TransferSession

# 帧控制字符
ZPAD = 0x2A  # '*'
ZDLE = 0x18
ZHEX = 0x42  # 'B'
ZBIN = 0x41  # 'A'

# 帧结束符
ZCRCE = 0x68  # 'h' 帧结束，下一字节是 CRC
ZCRCG = 0x69  # 'i' 帧继续，不等待 ACK
ZCRCQ = 0x6A  # 'j' 帧继续，等待 ZACK
ZCRCW = 0x6B  # 'k' 帧结束，等待 ZACK

# 帧类型
ZRQINIT = 0
ZRINIT = 1
ZSINIT = 2
ZACK = 3
ZFILE = 4
ZSKIP = 5
ZNAK = 6
ZABORT = 7
ZFIN = 8
ZRPOS = 9
ZDATA = 10
ZEOF = 11
ZFERR = 12
ZCRC = 13
ZCHALLENGE = 14
ZCOMPL = 15
ZCAN = 16
ZFREECNT = 17
ZCOMMAND = 18
ZSTDERR = 19

# ZRINIT 标志
CANFDX = 0x01
CANOVIO = 0x02
CANBRK = 0x04
CANCRY = 0x08
CANLZW = 0x10
CANFC32 = 0x20
ESCCTL = 0x40
ESC8 = 0x80

# 不宣告 CANFC32：本实现固定使用 CRC16，避免 lrzsz 切换到 32-bit FCS
ZRINIT_FLAGS = CANOVIO
RX_BUFFER_SIZE = 32768
DEFAULT_FRAME_SIZE = 4096
# Windows 串口驱动缓冲通常只有 4 KB；单帧过大（尤其是控制字符转义翻倍后）
# 会丢字节。超过该值就自动缩短本帧，保证协议稳定。
MAX_WIRE_FRAME = 3328
HEADER_TIMEOUT = 20.0
START_TIMEOUT = 120.0

_HEX_RE = re.compile(rb"^[0-9A-Fa-f]{14}$")


def _u32(value: int) -> bytes:
    value &= 0xFFFFFFFF
    return bytes((value & 0xFF, (value >> 8) & 0xFF, (value >> 16) & 0xFF, (value >> 24) & 0xFF))


def _from_u32(data: bytes) -> int:
    return data[0] | (data[1] << 8) | (data[2] << 16) | (data[3] << 24)


def make_hex_header(htype: int, hdr: bytes = b"\0\0\0\0") -> bytes:
    """构造 ZMODEM 十六进制头：``**\\x18B<type><4字节><CRC16>\\r\\n``。"""
    hdr = (hdr + b"\0\0\0\0")[:4]
    body = bytes([htype & 0xFF]) + hdr
    crc = crc16(body)
    return b"**\x18B" + body.hex().upper().encode("ascii") + f"{crc:04X}".encode("ascii") + b"\r\n"


def encode_zdata(data: bytes, escape_controls: bool = True) -> bytes:
    """ZDLE 转义。接收端用 ZDLE + (byte ^ 0x40) 还原。"""
    out = bytearray()
    for byte in data:
        if byte == ZDLE or (escape_controls and (byte < 0x20 or byte == 0x7F)):
            out.append(ZDLE)
            out.append(byte ^ 0x40)
        else:
            out.append(byte)
    return bytes(out)


def make_subpacket(data: bytes, frame_end: int, escape_controls: bool = True) -> bytes:
    """构造一个 ZDATA 子包：长度字节 + 数据 + 帧结束符 + CRC16。"""
    length = len(data) & 0xFF  # 0 表示 256
    crc = crc16(data)
    payload = bytes([length]) + data
    return (
        encode_zdata(payload, escape_controls)
        + bytes([frame_end])
        + encode_zdata(bytes([(crc >> 8) & 0xFF, crc & 0xFF]), escape_controls)
    )


@dataclass
class ZHeader:
    htype: int
    hdr: bytes


class FrameCrcError(ProtocolError):
    """子包 CRC 校验失败。

    出错时整帧（长度、数据、结束符、CRC）都已读完，字节流仍停在下一帧
    的帧头处，因此**不能**再调用 ``_drain_frame()`` 丢弃后续字节，否则会把
    对端重发过来的帧头吃掉，只能靠 20 秒超时重新握手。
    """


class ZmodemIO:
    """带缓冲的 ZMODEM 帧读取器。"""

    def __init__(self, stream: ByteStream, cancel: Optional[threading.Event] = None) -> None:
        self.stream = stream
        self.cancel = cancel
        self._buf = bytearray()
        self._pushback = bytearray()

    def _check(self) -> None:
        check_cancel(self.cancel)

    def _raw_byte(self, deadline: float) -> Optional[int]:
        if self._pushback:
            return self._pushback.pop(0)
        if self._buf:
            return self._buf.pop(0)
        while True:
            self._check()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            chunk = self.stream.read(256, min(0.2, remaining))
            if chunk:
                self._buf.extend(chunk)
                return self._buf.pop(0)

    def _unescaped_byte(self, deadline: float) -> Optional[int]:
        value = self._raw_byte(deadline)
        if value is None:
            return None
        if value == ZDLE:
            value = self._raw_byte(deadline)
            if value is None:
                return None
            return value ^ 0x40
        return value

    def read_header(self, timeout: float) -> Optional[ZHeader]:
        """扫描并读取一个合法头；超时返回 None。"""
        deadline = time.monotonic() + timeout
        can_count = 0
        while True:
            value = self._raw_byte(deadline)
            if value is None:
                return None
            if value == ZDLE:
                can_count += 1
                if can_count >= 5:
                    raise TransferCancelled("对端发送了取消序列 (CAN)")
                continue
            can_count = 0
            if value != ZPAD:
                continue
            second = self._raw_byte(deadline)
            if second is None:
                return None
            if second == ZPAD:
                third = self._raw_byte(deadline)
                if third is None:
                    return None
                if third != ZDLE:
                    continue
                marker = self._raw_byte(deadline)
                if marker is None:
                    return None
                header = self._parse_header(marker, deadline)
                if header is not None:
                    return header
            elif second == ZDLE:
                marker = self._raw_byte(deadline)
                if marker is None:
                    return None
                header = self._parse_header(marker, deadline)
                if header is not None:
                    return header

    def _parse_header(self, marker: int, deadline: float) -> Optional[ZHeader]:
        if marker == ZHEX:
            chars = bytearray()
            for _ in range(14):
                value = self._raw_byte(deadline)
                if value is None:
                    return None
                chars.append(value)
            if not _HEX_RE.match(bytes(chars)):
                return None
            try:
                body = bytes.fromhex(chars.decode("ascii"))
            except ValueError:
                return None
            htype = body[0]
            hdr = body[1:5]
            crc = (body[5] << 8) | body[6]
            if crc16(body[:5]) != crc:
                return None
            self._consume_hex_terminator(deadline)
            return ZHeader(htype, hdr)
        if marker == ZBIN:
            body = bytearray()
            for _ in range(7):
                value = self._unescaped_byte(deadline)
                if value is None:
                    return None
                body.append(value)
            htype = body[0]
            hdr = bytes(body[1:5])
            crc = (body[5] << 8) | body[6]
            if crc16(bytes(body[:5])) != crc:
                return None
            return ZHeader(htype, hdr)
        return None

    def _consume_hex_terminator(self, deadline: float) -> None:
        """吃掉十六进制头结尾的 CR LF。

        必须等终止符真正到达再消费。串口一次 read 只拿到部分字节时，
        如果头读完了而 CR LF 还在路上就直接返回，那个 0x0D 会被紧接着的
        read_subpacket() 当成子包长度字节（13），整条字节流就此错位：
        接收端于是反复要求重发同一数据段，发送端重发后再次撞上同样的切分，
        连续几次就报“接收方连续要求重发同一数据段”而中止。
        """
        limit = min(deadline, time.monotonic() + 0.2)
        value = self._raw_byte(limit)
        if value is None:
            return
        if value == 0x0D:  # CR，通常后面跟 LF
            nxt = self._raw_byte(limit)
            if nxt is not None and nxt != 0x0A:
                self._pushback.append(nxt)
        elif value == 0x0A:  # 只有 LF
            return
        else:  # 不是终止符，放回给下一次解析
            self._pushback.append(value)

    def read_subpacket(self, timeout: float) -> tuple[bytes, int]:
        """读取一个数据子包，返回 (数据, 帧结束符)。出错抛 ProtocolError。"""
        deadline = time.monotonic() + timeout
        length = self._unescaped_byte(deadline)
        if length is None:
            raise TransferTimeout("读取 ZMODEM 数据超时")
        count = 256 if length == 0 else length
        data = bytearray()
        for _ in range(count):
            value = self._unescaped_byte(deadline)
            if value is None:
                raise TransferTimeout("读取 ZMODEM 数据超时")
            data.append(value)
        end = self._raw_byte(deadline)
        if end is None:
            raise TransferTimeout("读取 ZMODEM 帧结束符超时")
        if end == ZDLE:  # 宽松处理：少数实现会转义帧结束符
            end2 = self._raw_byte(deadline)
            if end2 is None:
                raise TransferTimeout("读取 ZMODEM 帧结束符超时")
            end = end2 ^ 0x40
        if end not in (ZCRCE, ZCRCG, ZCRCQ, ZCRCW):
            raise ProtocolError(f"无效的 ZMODEM 帧结束符 0x{end:02X}")
        hi = self._unescaped_byte(deadline)
        lo = self._unescaped_byte(deadline)
        if hi is None or lo is None:
            raise TransferTimeout("读取 ZMODEM CRC 超时")
        expected = (hi << 8) | lo
        if crc16(bytes(data)) != expected:
            raise FrameCrcError("ZMODEM 数据 CRC 校验失败")
        return bytes(data), end

    def read_raw_byte(self, timeout: float = 1.0) -> Optional[int]:
        return self._raw_byte(time.monotonic() + timeout)


# ---------------------------------------------------------------------------
# 自动检测：终端空闲时识别对端发来的 ZMODEM 请求
# ---------------------------------------------------------------------------
def _parse_hex_at(data: bytes, pos: int) -> Optional[tuple[ZHeader, int]]:
    if data[pos:pos + 3] != b"**\x18":
        return None
    if pos + 3 >= len(data) or data[pos + 3] not in (ZHEX, ZBIN):
        return None
    if data[pos + 3] == ZHEX:
        raw = data[pos + 4:pos + 18]
        if len(raw) < 14 or not _HEX_RE.match(raw):
            return None
        body = bytes.fromhex(raw.decode("ascii"))
        crc = (body[5] << 8) | body[6]
        if crc16(body[:5]) != crc:
            return None
        return ZHeader(body[0], body[1:5]), pos + 18
    return None


def find_zmodem_request(data: bytes) -> Optional[tuple[int, int]]:
    """在终端字节流中查找 ZRQINIT / ZFILE 十六进制头。

    返回 ``(起始偏移, 帧类型)``；用于自动进入接收模式。
    """
    pos = 0
    while True:
        idx = data.find(b"**\x18", pos)
        if idx < 0:
            return None
        parsed = _parse_hex_at(data, idx)
        if parsed is not None:
            header, _ = parsed
            if header.htype in (ZRQINIT, ZFILE):
                return idx, header.htype
        pos = idx + 1


# ---------------------------------------------------------------------------
# 发送
# ---------------------------------------------------------------------------
class ZmodemSender(TransferSession):
    """ZMODEM 批量发送。

    ``remote_command`` 非空时，会在握手前自动发送该命令（例如 ``rz -y``），
    从而不必在对端手工敲命令。两端都使用本软件时留空即可：接收端会自动
    识别 ZRQINIT 并应答。
    """

    name = "ZMODEM 发送"
    supports_pause = True

    def __init__(
        self,
        stream: ByteStream,
        paths: list[str],
        progress: Optional[ProgressCallback] = None,
        cancel: Optional[threading.Event] = None,
        remote_command: str = "",
        handshake_timeout: float = 20.0,
        frame_size: int = DEFAULT_FRAME_SIZE,
        names: Optional[dict[str, str]] = None,
    ) -> None:
        super().__init__(stream, progress, cancel)
        self.paths = [p for p in paths if os.path.isfile(p)]
        self._remote_names: dict[str, str] = {}
        for value_path, value_name in (names or {}).items():
            key = file_key(str(value_path))
            name = str(value_name).strip()
            if name:
                self._remote_names[key] = name
        self.remote_command = (remote_command or "").strip()
        self.handshake_timeout = handshake_timeout
        self.frame_size = max(256, min(4096, int(frame_size)))
        if not self.paths:
            raise TransferError("没有可发送的文件")

    def _remote_name(self, path: str) -> str:
        """接收端保存时使用的文件名：优先别名，否则原文件名。"""
        return self._remote_names.get(file_key(path)) or os.path.basename(path)

    def update_names(self, names: Optional[dict[str, str]]) -> None:
        """替换别名表；尚未开始发送的文件会使用新名字。"""
        updated: dict[str, str] = {}
        for value_path, value_name in (names or {}).items():
            key = file_key(str(value_path))
            name = str(value_name).strip()
            if name:
                updated[key] = name
        self._remote_names = updated

    def run(self) -> TransferResult:
        io = ZmodemIO(self.stream, self.cancel)
        sizes = [os.path.getsize(p) for p in self.paths]
        total = sum(sizes)
        reporter = ProgressReporter(
            self.progress, total, self._remote_name(self.paths[0]),
            index=1, count=len(self.paths),
        )
        try:
            if self.remote_command:
                command = self.remote_command
                if not command.endswith(("\r", "\n")):
                    command += "\r"
                reporter.update(0, f"自动执行远端命令：{self.remote_command}", force=True)
                self.stream.write(command.encode("utf-8", errors="replace"))
                time.sleep(0.3)
            reporter.update(0, "等待接收方应答（自动模式）…", force=True)
            flags, bufsize = self._handshake(io, reporter)
            # 接收方要求时才转义控制字符；默认 8-bit 直传，固件里的
            # 0x00/0xFF 不会膨胀，921600 下有效吞吐更高。
            escape_controls = bool(flags & ESCCTL)
            burst_size = max(self.frame_size, min(65536, bufsize or 8192))
            pipeline_frames = max(1, min(8, burst_size // max(1, self.frame_size)))

            sent_total = 0
            for index, (path, size) in enumerate(zip(self.paths, sizes), start=1):
                self._check_cancel()
                remote_name = self._remote_name(path)
                reporter.filename = remote_name
                reporter.index = index
                reporter.count = len(self.paths)
                reporter.update(sent_total, f"发送 {remote_name}", force=True)
                self._send_file(io, path, size, reporter, sent_total, escape_controls,
                                pipeline_frames, name=remote_name)
                sent_total += size

            self._finish(io)
            reporter.update(total, "完成", force=True)
            return TransferResult(list(self.paths), total,
                                  f"ZMODEM 发送完成：{len(self.paths)} 个文件，{human_size(total)}")
        except TransferCancelled:
            self._send_cancel()
            raise
        except BaseException:
            self._send_cancel()
            raise

    def _send_cancel(self) -> None:
        try:
            self.stream.write(bytes([ZDLE]) * 8)
        except Exception:
            pass

    def _handshake(self, io: ZmodemIO, reporter: ProgressReporter) -> tuple[int, int]:
        deadline = time.monotonic() + self.handshake_timeout
        next_send = 0.0
        while time.monotonic() < deadline:
            self._check_cancel()
            now = time.monotonic()
            if now >= next_send:
                self.stream.write(make_hex_header(ZRQINIT))
                next_send = now + 1.5
            header = io.read_header(min(0.5, max(0.05, deadline - now)))
            if header is None:
                continue
            if header.htype == ZRINIT:
                # ZRINIT 头：bufsize 低/高字节 + 保留 + 能力标志（ZF0=3）
                bufsize = header.hdr[0] | (header.hdr[1] << 8)
                return header.hdr[3], bufsize
            if header.htype == ZCHALLENGE:
                self.stream.write(make_hex_header(ZACK, header.hdr))
                continue
            if header.htype in (ZABORT, ZFERR):
                raise TransferError("接收方拒绝接收（ZABORT/ZFERR）")
        raise TransferTimeout(
            "等待接收方 ZRINIT 超时。\n"
            "两端都运行本软件时，请确认对端已打开串口并启用“自动接收 ZMODEM”；\n"
            "对端是 Linux shell 时，可在上传选项中填写 rz -y。"
        )

    def _send_file(
        self,
        io: ZmodemIO,
        path: str,
        size: int,
        reporter: ProgressReporter,
        base: int,
        escape_controls: bool,
        pipeline_frames: int = 1,
        name: Optional[str] = None,
    ) -> None:
        name = name or os.path.basename(path)
        mtime = int(os.path.getmtime(path))
        info = f"{name}\0{size} {mtime:o} 100644 0 0\0".encode("utf-8", errors="replace")
        # ZF0=ZCBIN，表示二进制传输（lrzsz 会读取该字节）
        self.stream.write(make_hex_header(ZFILE, b"\0\0\0\x01"))
        self.stream.write(make_subpacket(info, ZCRCW, escape_controls))
        position: Optional[int] = None
        deadline = time.monotonic() + HEADER_TIMEOUT
        while time.monotonic() < deadline:
            header = io.read_header(max(0.1, deadline - time.monotonic()))
            if header is None:
                raise TransferTimeout("等待接收方 ZRPOS 超时")
            if header.htype == ZRPOS:
                position = _from_u32(header.hdr)
                break
            if header.htype == ZSKIP:
                return
            if header.htype == ZACK:
                continue
            if header.htype in (ZABORT, ZFERR):
                raise TransferError("接收方中止了传输")
        if position is None:
            raise TransferTimeout("等待接收方 ZRPOS 超时")
        position = max(0, min(position, size))
        stalls = 0

        while position < size:
            self._check_cancel()
            burst_start = position
            frames_sent = 0
            # 连续发若干帧再统一收 ACK，把 USB 往返延迟藏在发送时间里。
            while position < size and frames_sent < pipeline_frames:
                chunk = self._read_at(path, position, min(self.frame_size, size - position))
                if not chunk:
                    break
                frame, used = self._build_data_frame(position, chunk, escape_controls, ZCRCW)
                self._write_frame(frame)
                if used <= 0:
                    break
                position += used
                frames_sent += 1
            if frames_sent == 0:
                break
            new_position = self._wait_burst_ack(io, frames_sent)
            if new_position is None:
                raise TransferTimeout("等待接收方确认数据超时")
            if new_position < 0:
                return
            if new_position <= burst_start:
                stalls += 1
                if stalls >= 4:
                    raise TransferError("接收方连续要求重发同一数据段，传输中止")
            else:
                stalls = 0
            position = max(0, min(new_position, size))
            reporter.update(base + position, "发送中")
            # 在一批数据被确认后检查暂停。ZMODEM 接收端超时后会一直重试并
            # 消耗重试次数，所以暂停期间按间隔只放行 1 个字节：对端会把它
            # 当作正常数据确认并重置重试计数，进度条基本不动。
            pause_state = {"pending": None, "next": None}

            def handle_pause_header(header) -> None:
                nonlocal position
                if header.htype in (ZABORT, ZFERR, ZCAN):
                    raise TransferError("接收方中止了传输")
                if header.htype in (ZSKIP, ZFIN):
                    raise TransferError("接收方在暂停期间结束了传输")
                if header.htype == ZACK:
                    ack = _from_u32(header.hdr)
                    if position < ack <= size:
                        position = ack
                    if pause_state["pending"] is not None and ack >= pause_state["pending"]:
                        pause_state["pending"] = None
                elif header.htype in (ZRPOS, ZNAK):
                    if header.htype == ZRPOS:
                        pos = _from_u32(header.hdr)
                        if pos <= size:
                            position = pos
                    pause_state["pending"] = None

            def pause_keepalive() -> None:
                while True:
                    header = io.read_header(0.02)
                    if header is None:
                        break
                    handle_pause_header(header)
                now = time.monotonic()
                if pause_state["next"] is None:
                    pause_state["next"] = now
                if (
                    pause_state["pending"] is None
                    and position < size
                    and now - pause_state["next"] >= self.pause_keepalive_interval
                ):
                    chunk = self._read_at(path, position, 1)
                    if chunk:
                        frame, _used = self._build_data_frame(position, chunk, escape_controls)
                        self._write_frame(frame)
                        pause_state["pending"] = position + len(chunk)
                        pause_state["next"] = now

            paused_at = position
            self._wait_if_paused(pause_keepalive)
            # 恢复时可能还有一个 1 字节保活帧的确认在路上。如果不先同步
            # 偏移，主循环会从旧位置发整批数据，对端会连回多个 ZRPOS，
            # 被误判成“连续要求重发同一数据段”。
            if pause_state["pending"] is not None:
                sync_deadline = time.monotonic() + 1.0
                while (
                    pause_state["pending"] is not None
                    and time.monotonic() < sync_deadline
                ):
                    self._check_cancel()
                    header = io.read_header(0.05)
                    if header is not None:
                        handle_pause_header(header)
            if position > paused_at:
                stalls = 0

        # 文件结束
        while True:
            self._check_cancel()
            self.stream.write(make_hex_header(ZEOF, _u32(size)))
            result = self._wait_eof_ack(io)
            if result == "ok":
                return
            if isinstance(result, int):
                position = result
                while position < size:
                    self._check_cancel()
                    chunk = self._read_at(path, position, min(self.frame_size, size - position))
                    frame, used = self._build_data_frame(position, chunk, escape_controls)
                    self._write_frame(frame)
                    new_position = self._wait_data_ack(io, position + used)
                    if new_position is None:
                        raise TransferTimeout("等待接收方确认数据超时")
                    position = new_position
                    reporter.update(base + position, "发送中")
                continue
            raise TransferError("接收方未确认文件结束 (ZEOF)")

    def _build_data_frame(
        self, position: int, chunk: bytes, escape_controls: bool,
        final_end: int = ZCRCW,
    ) -> tuple[bytes, int]:
        """构造一帧，必要时缩短数据，避免转义后超出串口驱动缓冲。"""
        while True:
            parts = (len(chunk) + 255) // 256
            # 头部 + 每个子包的 LEN/结束符/CRC 余量。
            limit = MAX_WIRE_FRAME - 24 - 5 * parts
            if self._encoded_size(chunk, escape_controls) <= limit or len(chunk) <= 512:
                break
            chunk = chunk[:max(512, len(chunk) - 512)]

        pieces = [chunk[i:i + 256] for i in range(0, len(chunk), 256)]
        frame = bytearray(make_hex_header(ZDATA, _u32(position)))
        for i, part in enumerate(pieces):
            end = final_end if i == len(pieces) - 1 else ZCRCG
            frame.extend(make_subpacket(part, end, escape_controls))
        return bytes(frame), len(chunk)

    @staticmethod
    def _encoded_size(data: bytes, escape_controls: bool) -> int:
        extra = 0
        if escape_controls:
            for byte in data:
                if byte == ZDLE or byte < 0x20 or byte == 0x7F:
                    extra += 1
        else:
            extra = data.count(bytes([ZDLE]))
        return len(data) + extra

    def _write_frame(self, frame: bytes) -> None:
        """分块写入大帧。

        Windows 串口驱动的发送/接收缓冲区通常只有 4 KB，单次写入 4 KB
        数据帧会丢掉尾部字节；按 2 KB 写入可避免溢出。
        """
        for offset in range(0, len(frame), 2048):
            self.stream.write(frame[offset:offset + 2048])

    def _wait_burst_ack(self, io: ZmodemIO, frames: int) -> Optional[int]:
        """等待流水线里的确认，返回可继续发送的位置。

        收到 ZRPOS 时不能立刻返回：暂停后恢复时，对端上一批超时请求的
        ZRPOS 可能还在路上，而本批数据的 ZACK 紧跟其后。如果见到第一个
        ZRPOS 就重发，会重复触发重发甚至被误判成“连续要求重发同一数据段”。
        这里在 ZRPOS 之后继续收一小段安静期，让在途的 ACK 落地，再根据
        最靠后的确认/ZRPOS 决定从哪继续。
        """
        latest: Optional[int] = None
        zpos: Optional[int] = None
        acks = 0
        quiet_until: Optional[float] = None
        # 一批最多 8 帧，正常几百毫秒内应全部确认；等 5 秒后
        # 仍未收齐就按已确认的位置继续，避免卡死。
        deadline = time.monotonic() + 5.0
        while acks < frames:
            now = time.monotonic()
            if now >= deadline:
                break
            if quiet_until is not None and now >= quiet_until:
                break
            timeout = min(0.5, deadline - now)
            if quiet_until is not None:
                timeout = min(timeout, max(0.01, quiet_until - now))
            header = io.read_header(timeout)
            if header is None:
                continue
            if header.htype == ZACK:
                latest = _from_u32(header.hdr)
                acks += 1
            elif header.htype == ZRPOS:
                zpos = _from_u32(header.hdr)
                quiet_until = time.monotonic() + 0.2
            elif header.htype == ZSKIP:
                return -1
            elif header.htype in (ZABORT, ZFERR):
                return -1
            if quiet_until is not None:
                quiet_until = time.monotonic() + 0.2
        if zpos is None:
            return latest
        if latest is None:
            return zpos
        return max(latest, zpos)

    def _wait_data_ack(self, io: ZmodemIO, expected: int) -> Optional[int]:
        deadline = time.monotonic() + HEADER_TIMEOUT
        while time.monotonic() < deadline:
            header = io.read_header(max(0.1, deadline - time.monotonic()))
            if header is None:
                return None
            if header.htype == ZACK:
                return _from_u32(header.hdr)
            if header.htype == ZRPOS:
                return _from_u32(header.hdr)
            if header.htype == ZSKIP:
                return -1
            if header.htype in (ZABORT, ZFERR):
                return -1
        return None

    def _wait_eof_ack(self, io: ZmodemIO) -> str | int:
        deadline = time.monotonic() + HEADER_TIMEOUT
        while time.monotonic() < deadline:
            header = io.read_header(max(0.1, deadline - time.monotonic()))
            if header is None:
                return "timeout"
            if header.htype == ZRINIT:
                return "ok"
            if header.htype == ZRPOS:
                return _from_u32(header.hdr)
            if header.htype in (ZABORT, ZFERR):
                return "abort"
        return "timeout"

    def _finish(self, io: ZmodemIO) -> None:
        self.stream.write(make_hex_header(ZFIN))
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            header = io.read_header(max(0.1, deadline - time.monotonic()))
            if header is None:
                break
            if header.htype == ZFIN:
                self.stream.write(b"OO")
                return
            if header.htype in (ZABORT, ZCAN):
                break
        # 对端可能已经关闭，发送 OO 作为收尾
        try:
            self.stream.write(b"OO")
        except Exception:
            pass

    @staticmethod
    def _read_at(path: str, offset: int, count: int) -> bytes:
        with open(path, "rb") as fh:
            fh.seek(offset)
            return fh.read(count)


# ---------------------------------------------------------------------------
# 接收
# ---------------------------------------------------------------------------
class ZmodemReceiver(TransferSession):
    """ZMODEM 接收。显式接收或由终端自动检测触发。"""

    name = "ZMODEM 接收"
    destination_mutable = True

    def __init__(
        self,
        stream: ByteStream,
        directory: str,
        progress: Optional[ProgressCallback] = None,
        cancel: Optional[threading.Event] = None,
        overwrite: bool = False,
        start_timeout: float = START_TIMEOUT,
        skip_patterns: Optional[list[str]] = None,
        escape_controls: bool = False,
    ) -> None:
        super().__init__(stream, progress, cancel)
        self.directory = directory
        self.overwrite = overwrite
        self.start_timeout = start_timeout
        # 默认不转义所有控制字符：8-bit 文件传输更快，固件里的 0x00
        # 不会翻倍。只有 XON/XOFF 流控时才需要 ESCCTL。
        self.escape_controls = escape_controls
        self.io = ZmodemIO(stream, self.cancel)
        self.skip_patterns = skip_patterns or []
        #: 本次会话的数据帧错误次数：CRC 校验失败、帧错位要求重发都算一次。
        self.frame_errors = 0

    def run(self) -> TransferResult:
        os.makedirs(self.directory, exist_ok=True)
        reporter = ProgressReporter(self.progress, 0, "")
        saved: list[str] = []
        total = 0
        index = 0
        self._send_zrinit()
        reporter.update(0, "等待 ZMODEM 发送方…", force=True)
        deadline = time.monotonic() + self.start_timeout
        next_zrinit = time.monotonic() + 2.0
        try:
            while True:
                self._check_cancel()
                if time.monotonic() > deadline:
                    raise TransferTimeout("等待 ZMODEM 发送方超时")
                if time.monotonic() >= next_zrinit:
                    self._send_zrinit()
                    next_zrinit = time.monotonic() + 2.0
                header = self.io.read_header(0.5)
                if header is None:
                    continue
                if header.htype == ZRQINIT:
                    self._send_zrinit()
                    deadline = time.monotonic() + self.start_timeout
                    continue
                if header.htype == ZSINIT:
                    # 可选：发送方 attention string；读取并 ACK
                    try:
                        self.io.read_subpacket(HEADER_TIMEOUT)
                    except TransferError:
                        pass
                    self.stream.write(make_hex_header(ZACK, _u32(0)))
                    continue
                if header.htype == ZFILE:
                    index += 1
                    result = self._receive_file(reporter, index)
                    if result is not None:
                        path, size, file_index = result
                        saved.append(path)
                        total += size
                        index = file_index
                    self._send_zrinit()
                    deadline = time.monotonic() + self.start_timeout
                    next_zrinit = time.monotonic() + 2.0
                    continue
                if header.htype == ZFIN:
                    self._send_fin()
                    break
                if header.htype in (ZABORT, ZFERR):
                    raise TransferError("发送方中止了传输")
                if header.htype == ZSKIP:
                    continue
        except TransferCancelled:
            self._send_cancel()
            raise
        except BaseException:
            self._send_cancel()
            raise
        message = f"ZMODEM 接收完成：{len(saved)} 个文件，{human_size(total)}"
        if not saved:
            message = "ZMODEM 会话结束，没有收到文件"
        return TransferResult(saved, total, message, frame_errors=self.frame_errors)

    def _send_zrinit(self) -> None:
        # 标准布局：bufsize 低字节、高字节、保留、能力标志
        flags = ZRINIT_FLAGS | (ESCCTL if self.escape_controls else 0)
        hdr = bytes([
            RX_BUFFER_SIZE & 0xFF,
            (RX_BUFFER_SIZE >> 8) & 0xFF,
            0,
            flags,
        ])
        self.stream.write(make_hex_header(ZRINIT, hdr))

    def _send_fin(self) -> None:
        self.stream.write(make_hex_header(ZFIN))
        try:
            self.stream.write(b"OO")
        except Exception:
            pass

    def _send_cancel(self) -> None:
        try:
            self.stream.write(bytes([ZDLE]) * 8)
        except Exception:
            pass

    def _receive_file(self, reporter: ProgressReporter, index: int):
        info, _end = self.io.read_subpacket(HEADER_TIMEOUT)
        name, size = parse_file_info(info)
        if not name:
            self.stream.write(make_hex_header(ZSKIP))
            return None
        if self._should_skip(name):
            self.stream.write(make_hex_header(ZSKIP))
            return None
        name = safe_filename(name)
        path = os.path.join(self.directory, name)
        if os.path.exists(path) and not self.overwrite:
            path = unique_path(self.directory, name)
        tmp = path + ".part"
        reporter.filename = os.path.basename(path)
        reporter.total = size
        reporter.index = index
        reporter.count = max(index, 1)
        reporter.update(0, "接收中", force=True)
        self.stream.write(make_hex_header(ZRPOS, _u32(0)))
        received = 0
        try:
            with open(tmp, "wb") as fh:
                while True:
                    self._check_cancel()
                    header = self.io.read_header(HEADER_TIMEOUT)
                    if header is None:
                        self.stream.write(make_hex_header(ZRPOS, _u32(received)))
                        continue
                    if header.htype == ZDATA:
                        offset = _from_u32(header.hdr)
                        if offset != received:
                            # 丢弃本帧，请求从已确认位置重发
                            self.frame_errors += 1
                            self._drain_frame()
                            self.stream.write(make_hex_header(ZRPOS, _u32(received)))
                            continue
                        frame = bytearray()
                        frame_end = ZCRCG
                        try:
                            while True:
                                data, frame_end = self.io.read_subpacket(HEADER_TIMEOUT)
                                frame.extend(data)
                                if frame_end in (ZCRCW, ZCRCQ, ZCRCE):
                                    break
                        except FrameCrcError:
                            # 整帧已读完、字节流仍对齐，直接请求重发；
                            # 这里若再 _drain_frame() 会吃掉重发帧的帧头。
                            self.frame_errors += 1
                            self.stream.write(make_hex_header(ZRPOS, _u32(received)))
                            continue
                        except ProtocolError:
                            self.frame_errors += 1
                            self._drain_frame()
                            self.stream.write(make_hex_header(ZRPOS, _u32(received)))
                            continue
                        fh.write(frame)
                        received += len(frame)
                        reporter.update(received, "接收中")
                        if frame_end == ZCRCW:
                            self.stream.write(make_hex_header(ZACK, _u32(received)))
                        elif frame_end == ZCRCQ:
                            self.stream.write(make_hex_header(ZACK, _u32(received)))
                        # ZCRCE 不要求 ACK，保持与标准实现一致
                    elif header.htype == ZEOF:
                        expected = _from_u32(header.hdr)
                        if expected != received:
                            self.stream.write(make_hex_header(ZRPOS, _u32(received)))
                            continue
                        if size and received > size:
                            fh.truncate(size)
                            received = size
                        break
                    elif header.htype == ZFIN:
                        raise TransferError("发送方在文件结束前发送了 ZFIN")
                    elif header.htype in (ZABORT, ZFERR):
                        raise TransferError("发送方中止了传输")
                    elif header.htype == ZSKIP:
                        raise TransferError("发送方跳过了文件")
            os.replace(tmp, path)
        except BaseException:
            try:
                os.remove(tmp)
            except OSError:
                pass
            raise
        reporter.update(received, "完成", force=True)
        return path, received, index + 1

    def _drain_frame(self) -> None:
        """尽力读掉一个已错位的数据帧，避免立刻再次错位。"""
        try:
            while True:
                _, end = self.io.read_subpacket(2.0)
                if end in (ZCRCW, ZCRCQ, ZCRCE):
                    return
        except Exception:
            return

    def _should_skip(self, name: str) -> bool:
        for pattern in self.skip_patterns:
            if pattern and pattern in name:
                return True
        return False


def parse_file_info(info: bytes) -> tuple[str, int]:
    """解析 ZFILE 子包中的 ``文件名\\0大小 时间 权限 ...\\0``。"""
    parts = info.split(b"\0")
    if not parts or not parts[0]:
        return "", 0
    name = parts[0].decode("utf-8", errors="replace")
    size = 0
    if len(parts) > 1:
        meta = parts[1].decode("ascii", errors="ignore").split()
        if meta:
            try:
                size = int(meta[0], 10)
            except ValueError:
                size = 0
    return name, max(0, size)
