"""Kermit 基础实现（单窗口、6-bit 校验、7/8-bit 透明数据）。

实现的是 Kermit 的“最小可用子集”：
- S 包协商 MAXL/TIMO/NPAD/PADC/EOL/QCTL/EBQ/BCT；
- F 文件名包、D 数据包、Z 文件结束包、B 传输结束包；
- 每包 ACK/NAK，自动重发；
- 使用 QCTL('#' + char^0x40) 编码控制字符。

未实现滑动窗口、长包、压缩和属性包；对本软件两端以及支持基础
Kermit 的对端可用。日常大文件传输建议优先使用 ZMODEM。
"""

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
    human_size,
    safe_filename,
    unique_path,
)
from .base import TransferSession

MARK = 0x01
DEFAULT_MAXL = 94
DATA_LIMIT = 90
QCTL = "#"
TIMEOUT = 10.0
RETRIES = 10


def tochar(value: int) -> str:
    return chr((value & 0x3F) + 32)


def unchar(char: int) -> int:
    return (char - 32) & 0x3F


def checksum6(data: bytes) -> int:
    total = sum(data)
    return (total + ((total & 192) // 64)) & 0x3F


def encode_data(data: bytes) -> bytes:
    out = bytearray()
    for byte in data:
        if byte == ord(QCTL):
            out.extend(b"##")
        elif byte < 0x20 or byte == 0x7F:
            out.append(ord(QCTL))
            out.append(byte ^ 0x40)
        else:
            out.append(byte)
    return bytes(out)


def decode_data(data: bytes) -> bytes:
    out = bytearray()
    i = 0
    while i < len(data):
        byte = data[i]
        if byte == ord(QCTL) and i + 1 < len(data):
            if data[i + 1] == ord(QCTL):
                out.append(ord(QCTL))
            else:
                out.append(data[i + 1] ^ 0x40)
            i += 2
        else:
            out.append(byte)
            i += 1
    return bytes(out)


def make_packet(seq: int, ptype: str, data: bytes = b"", encode: bool = True) -> bytes:
    encoded = encode_data(data) if encode else data
    length = 3 + len(encoded)
    if length > 95:
        raise ProtocolError("Kermit 包过长")
    body = bytes([length + 32, (seq & 0x3F) + 32, ord(ptype)]) + encoded
    check = checksum6(body)
    return bytes([MARK]) + body + bytes([check + 32, 0x0D])


def parse_packet(data: bytes) -> Optional[tuple[int, str, bytes]]:
    """解析从 LEN 到 CHECK 的字节（不含 MARK 与 EOL），返回原始 Data。"""
    if len(data) < 4:
        return None
    body = data[:-1]
    checksum = data[-1]
    if checksum < 32:
        return None
    if checksum6(body) != (checksum - 32):
        return None
    try:
        length = data[0] - 32
        seq = data[1] - 32
        ptype = chr(data[2])
    except IndexError:
        return None
    if length < 3 or length != len(body):
        return None
    return seq & 0x3F, ptype, body[3:]


def params_string() -> bytes:
    # MAXL, TIMO, NPAD, PADC, EOL, QCTL, EBQ, BCT（按 Kermit 规范逐字符编码）
    return (
        tochar(DEFAULT_MAXL)
        + tochar(10)
        + tochar(0)
        + "@"
        + tochar(13)
        + QCTL
        + "N"
        + "1"
    ).encode("ascii")


class KermitPacketIO:
    def __init__(self, stream: ByteStream, cancel: Optional[threading.Event] = None) -> None:
        self.stream = stream
        self.cancel = cancel or threading.Event()
        self.buffer = bytearray()

    def _fill(self, deadline: float) -> bool:
        while time.monotonic() < deadline:
            check_cancel(self.cancel)
            chunk = self.stream.read(512, min(0.2, max(0.01, deadline - time.monotonic())))
            if chunk:
                self.buffer.extend(chunk)
                return True
        return False

    def read_packet(self, timeout: float) -> Optional[tuple[int, str, bytes, bool]]:
        deadline = time.monotonic() + timeout
        while True:
            if not self.buffer and not self._fill(deadline):
                return None
            start = self.buffer.find(bytes([MARK]))
            if start < 0:
                self.buffer.clear()
                continue
            if start:
                del self.buffer[:start]
            if len(self.buffer) < 3:
                if not self._fill(deadline):
                    return None
                continue
            length = self.buffer[1] - 32
            if length < 3 or length > 95:
                del self.buffer[0]
                continue
            total = 3 + length  # MARK + LEN + (SEQ..CHECK) + EOL
            while len(self.buffer) < total:
                if not self._fill(deadline):
                    return None
            chunk = bytes(self.buffer[:total])
            del self.buffer[:total]
            if chunk[-1] != 0x0D:
                continue
            parsed = parse_packet(chunk[1:-1])
            if parsed is None:
                return 0, "?", b"", False
            seq, ptype, data = parsed
            return seq, ptype, data, True

    def send(self, packet: bytes) -> None:
        self.stream.write(packet)


class KermitSender(TransferSession):
    name = "Kermit 发送"
    supports_pause = True

    def __init__(
        self,
        stream: ByteStream,
        paths: list[str],
        progress: Optional[ProgressCallback] = None,
        cancel: Optional[threading.Event] = None,
    ) -> None:
        super().__init__(stream, progress, cancel)
        self.paths = [p for p in paths if os.path.isfile(p)]
        self._last_data_packet: Optional[bytes] = None
        self._pause_keepalive_at: Optional[float] = None
        if not self.paths:
            raise TransferError("没有可发送的文件")

    def run(self) -> TransferResult:
        io = KermitPacketIO(self.stream, self.cancel)
        sizes = [os.path.getsize(p) for p in self.paths]
        total = sum(sizes)
        reporter = ProgressReporter(self.progress, total, os.path.basename(self.paths[0]),
                                    index=1, count=len(self.paths))
        seq = 0
        try:
            reporter.update(0, "Kermit 协商中…", force=True)
            self._send_expect_ack(io, seq, "S", params_string(), encode=False)
            seq = (seq + 1) & 0x3F
            sent_total = 0
            for index, (path, size) in enumerate(zip(self.paths, sizes), start=1):
                reporter.filename = os.path.basename(path)
                reporter.index = index
                reporter.count = len(self.paths)
                reporter.update(sent_total, f"发送 {os.path.basename(path)}", force=True)
                self._send_expect_ack(io, seq, "F", os.path.basename(path).encode("utf-8"))
                seq = (seq + 1) & 0x3F
                with open(path, "rb") as fh:
                    while True:
                        self._check_cancel()
                        chunk = self._read_chunk(fh)
                        if not chunk:
                            break
                        self._send_expect_ack(io, seq, "D", chunk)
                        seq = (seq + 1) & 0x3F
                        sent_total += len(chunk)
                        reporter.update(sent_total, "发送中")
                        # 数据包确认后才响应暂停；Kermit 接收端超时不重发请求时，
                        # 需要主动重发最后一个数据包保活。
                        self._wait_if_paused(lambda: self._pause_tick(io))
                        self._pause_keepalive_at = None
                self._send_expect_ack(io, seq, "Z", b"")
                seq = (seq + 1) & 0x3F
            self._send_expect_ack(io, seq, "B", b"")
            reporter.update(total, "完成", force=True)
            return TransferResult(list(self.paths), total,
                                  f"Kermit 发送完成：{len(self.paths)} 个文件，{human_size(total)}")
        except TransferCancelled:
            raise
        except BaseException:
            raise

    def _send_expect_ack(self, io: KermitPacketIO, seq: int, ptype: str, data: bytes,
                         encode: bool = True) -> None:
        packet = make_packet(seq, ptype, data, encode=encode)
        last_error = "超时"
        for _ in range(RETRIES):
            self._check_cancel()
            io.send(packet)
            deadline = time.monotonic() + TIMEOUT
            while time.monotonic() < deadline:
                result = io.read_packet(max(0.1, deadline - time.monotonic()))
                if result is None:
                    break
                rseq, rtype, rdata, valid = result
                if not valid:
                    continue
                if rtype == "Y" and rseq == seq:
                    if ptype == "D":
                        self._last_data_packet = packet
                    return
                if rtype == "N":
                    last_error = "对端 NAK"
                    break
                if rtype == "E":
                    raise TransferError(f"对端错误：{rdata.decode('utf-8', 'replace')}")
                if rtype == "Y" and rseq != seq:
                    continue
            time.sleep(0.2)
        raise TransferTimeout(f"Kermit {ptype} 包发送失败（{last_error}）")

    def _pause_tick(self, io: KermitPacketIO) -> None:
        """暂停时排空对端应答，并定期重发最后一个数据包。"""
        while True:
            result = io.read_packet(0.02)
            if result is None:
                break
            _seq, rtype, rdata, valid = result
            if valid and rtype == "E":
                raise TransferError(f"对端错误：{rdata.decode('utf-8', 'replace')}")
        if self._last_data_packet is None:
            return
        now = time.monotonic()
        if self._pause_keepalive_at is None:
            self._pause_keepalive_at = now
        if now - self._pause_keepalive_at >= self.pause_keepalive_interval:
            io.send(self._last_data_packet)
            self._pause_keepalive_at = time.monotonic()

    @staticmethod
    def _read_chunk(fh) -> bytes:
        """读取一段数据，保证经控制字符转义后不超过包长限制。"""
        position = fh.tell()
        chunk = fh.read(DATA_LIMIT)
        while chunk and len(encode_data(chunk)) > 91:
            chunk = chunk[:-1]
        fh.seek(position + len(chunk))
        return chunk


class KermitReceiver(TransferSession):
    name = "Kermit 接收"
    destination_mutable = True

    def __init__(
        self,
        stream: ByteStream,
        directory: str,
        progress: Optional[ProgressCallback] = None,
        cancel: Optional[threading.Event] = None,
        overwrite: bool = False,
        start_timeout: float = 300.0,
    ) -> None:
        super().__init__(stream, progress, cancel)
        self.directory = directory
        self.overwrite = overwrite
        self.start_timeout = start_timeout
        # 必须传 self.cancel：构造函数里的 cancel 可能是 None，
        # 否则等待数据时永远看不到界面的取消请求。
        self.io = KermitPacketIO(stream, self.cancel)

    def run(self) -> TransferResult:
        os.makedirs(self.directory, exist_ok=True)
        reporter = ProgressReporter(self.progress, 0, "")
        reporter.update(0, "等待 Kermit 发送方…", force=True)
        saved: list[str] = []
        total = 0
        index = 0
        path: Optional[str] = None
        tmp: Optional[str] = None
        fh = None
        expected_seq = 0

        def close_file(keep: bool = False):
            nonlocal fh, tmp, path
            if fh is not None:
                fh.close()
                fh = None
            if tmp:
                if keep and path:
                    try:
                        os.replace(tmp, path)
                    except OSError:
                        pass
                else:
                    try:
                        os.remove(tmp)
                    except OSError:
                        pass
            tmp = None
            path = None

        try:
            while True:
                self._check_cancel()
                result = self.io.read_packet(self.start_timeout if not saved else TIMEOUT)
                if result is None:
                    close_file()
                    if not saved:
                        raise TransferTimeout("等待 Kermit 发送方超时")
                    break
                seq, ptype, data, valid = result
                if not valid:
                    self.io.send(make_packet(expected_seq, "N"))
                    continue
                if ptype == "S":
                    self.io.send(make_packet(seq, "Y", params_string(), encode=False))
                    expected_seq = (seq + 1) & 0x3F
                    continue
                if ptype == "F":
                    close_file()
                    name = decode_data(data).decode("utf-8", errors="replace")
                    name = safe_filename(name)
                    path = os.path.join(self.directory, name)
                    if os.path.exists(path) and not self.overwrite:
                        path = unique_path(self.directory, name)
                    tmp = path + ".part"
                    try:
                        fh = open(tmp, "wb")
                    except OSError as exc:
                        self.io.send(make_packet(seq, "E", str(exc).encode("utf-8")))
                        raise TransferError(f"无法创建文件：{exc}") from exc
                    index += 1
                    reporter.filename = os.path.basename(path)
                    reporter.index = index
                    reporter.count = max(index, 1)
                    reporter.update(0, "接收中", force=True)
                    self.io.send(make_packet(seq, "Y"))
                    expected_seq = (seq + 1) & 0x3F
                    continue
                if ptype == "D":
                    if fh is None:
                        self.io.send(make_packet(seq, "E", b"no file"))
                    elif seq == ((expected_seq - 1) & 0x3F):
                        # ACK 丢失后的重发包：确认但不要重复写入
                        self.io.send(make_packet(seq, "Y"))
                    elif seq != expected_seq:
                        self.io.send(make_packet(seq, "N"))
                    else:
                        payload = decode_data(data)
                        fh.write(payload)
                        total += len(payload)
                        reporter.update(total, "接收中")
                        self.io.send(make_packet(seq, "Y"))
                        expected_seq = (seq + 1) & 0x3F
                    continue
                if ptype == "Z":
                    if fh is not None:
                        fh.flush()
                        fh.close()
                        fh = None
                    if tmp and path:
                        os.replace(tmp, path)
                        saved.append(path)
                    tmp = None
                    path = None
                    self.io.send(make_packet(seq, "Y"))
                    expected_seq = (seq + 1) & 0x3F
                    continue
                if ptype == "B":
                    close_file(keep=True)
                    self.io.send(make_packet(seq, "Y"))
                    break
                self.io.send(make_packet(seq, "Y"))
                expected_seq = (seq + 1) & 0x3F
            reporter.update(total, "完成", force=True)
            return TransferResult(saved, total,
                                  f"Kermit 接收完成：{len(saved)} 个文件，{human_size(total)}")
        except TransferCancelled:
            close_file(keep=False)
            raise
        except BaseException:
            close_file(keep=False)
            raise
