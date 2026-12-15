"""DPUART 协议测试：帧、校验、包大小、暂停/断开/继续。"""

import os
import sys
import threading
import time
import unittest
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))
sys.path.insert(0, str(BASE / "libs"))

from serialtransfer.core.common import TransferCancelled, TransferError
from serialtransfer.core.pipe import MemoryPipe
from serialtransfer.core.protocols.dpuart import (
    F_CANCEL,
    F_DATA,
    F_END,
    F_PAUSE,
    F_PAUSE_ACK,
    F_RESUME,
    F_RESUME_ACK,
    F_START,
    F_START_ACK,
    FRAME_ESC,
    FRAME_FLAG,
    DpuartFrameError,
    DpuartFrameIO,
    DpuartReceiver,
    DpuartSender,
    decode_frame,
    encode_frame,
    find_dpuart_request,
)
from tests.tmpdir import make_temp_dir, remove_temp_dir
from tests.tutil import run_pair, sha256


class BytesReader:
    """把一段字节当串口读，写出的内容丢弃。"""

    def __init__(self, data: bytes):
        self.data = data
        self.pos = 0
        self.written = bytearray()

    def write(self, data: bytes) -> None:
        self.written.extend(data)

    def read(self, max_bytes: int, timeout: float) -> bytes:
        if self.pos >= len(self.data):
            time.sleep(min(timeout, 0.005))
            return b""
        out = self.data[self.pos:self.pos + max_bytes]
        self.pos += len(out)
        return out

    def flush_input(self) -> None:
        pass


def _frame_types(data: bytes) -> list[int]:
    """如果一次写入正好是一整帧，返回它的类型。"""
    if len(data) < 4 or data[0] != FRAME_FLAG or data[-1] != FRAME_FLAG:
        return []
    try:
        frame = decode_frame(data[1:-1])
    except DpuartFrameError:
        return []
    return [frame.ftype]


class _Pair:
    """在后台线程里跑一对发送/接收会话。"""

    def __init__(self, receiver, sender):
        self.receiver = receiver
        self.sender = sender
        self.results = {}
        self.errors = {}
        self._threads = []
        for name, session in (("rx", receiver), ("tx", sender)):
            thread = threading.Thread(
                target=self._run, args=(name, session), daemon=True
            )
            self._threads.append(thread)

    def start(self):
        for thread in self._threads:
            thread.start()
        return self

    def _run(self, name, session):
        try:
            self.results[name] = session.run()
        except BaseException as exc:  # noqa: BLE001 - 测试里统一断言
            self.errors[name] = exc

    def wait_paused(self, timeout=8.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.errors:
                break
            if self.sender.disconnect_safe and self.receiver.disconnect_safe:
                return
            if "tx" in self.results or "rx" in self.results:
                break
            time.sleep(0.02)
        raise AssertionError(
            f"没有进入可断开串口的暂停状态：errors={self.errors} "
            f"sender={self.sender.disconnect_safe} receiver={self.receiver.disconnect_safe}"
        )

    def join(self, timeout=15.0):
        for thread in self._threads:
            thread.join(timeout)
        if any(thread.is_alive() for thread in self._threads):
            self.receiver.request_cancel()
            self.sender.request_cancel()
            raise TimeoutError("DPUART 会话线程没有结束")
        if self.errors:
            name, exc = next(iter(self.errors.items()))
            raise AssertionError(f"{name} 失败：{exc!r}") from exc
        return self.results["rx"], self.results["tx"]


class TapStream:
    def __init__(self, inner):
        self.inner = inner
        self.writes = bytearray()

    def write(self, data: bytes) -> None:
        self.writes.extend(data)
        self.inner.write(data)

    def read(self, max_bytes: int, timeout: float) -> bytes:
        return self.inner.read(max_bytes, timeout)

    def flush_input(self) -> None:
        self.inner.flush_input()


class CorruptingStream(TapStream):
    """把第一个 DATA 帧改坏一个字节，验证 NAK 重发。"""

    def __init__(self, inner):
        super().__init__(inner)
        self.corrupted = False

    def write(self, data: bytes) -> None:
        if not self.corrupted and len(data) > 32 and data[0] == FRAME_FLAG:
            try:
                frame = decode_frame(data[1:-1])
            except DpuartFrameError:
                frame = None
            if frame is not None and frame.ftype == F_DATA:
                payload = bytearray(data)
                index = len(payload) // 2
                while payload[index] in (FRAME_FLAG, FRAME_ESC, 0x7C, 0x7F):
                    index += 1
                payload[index] ^= 0x01
                data = bytes(payload)
                self.corrupted = True
        super().write(data)


class SwitchableStream:
    """可以模拟关闭/重新打开串口的流。"""

    def __init__(self, inner):
        self.inner = inner
        self._open = True
        self.write_count = 0
        self.seen_types: list[int] = []

    @property
    def is_open(self) -> bool:
        return self._open

    def set_open(self, value: bool) -> None:
        self._open = bool(value)

    def write(self, data: bytes) -> None:
        if not self._open:
            raise OSError("串口已关闭")
        self.write_count += 1
        self.seen_types.extend(_frame_types(data))
        self.inner.write(data)

    def read(self, max_bytes: int, timeout: float) -> bytes:
        if not self._open:
            time.sleep(min(timeout, 0.02))
            return b""
        return self.inner.read(max_bytes, timeout)

    def flush_input(self) -> None:
        if self._open:
            self.inner.flush_input()


class PauseTriggerStream(SwitchableStream):
    """检测到第一个数据帧后请求暂停，然后可以断开。"""

    def __init__(self, inner, on_first_data):
        super().__init__(inner)
        self.on_first_data = on_first_data

    def write(self, data: bytes) -> None:
        super().write(data)
        if self.on_first_data is not None and F_DATA in _frame_types(data):
            callback = self.on_first_data
            self.on_first_data = None
            callback()


class TestDpuartFrames(unittest.TestCase):
    def test_encode_decode_and_escaping(self):
        payload = bytes(range(256)) * 3
        wire = encode_frame(F_DATA, 0x12345678, 7, 4096, payload)
        self.assertEqual(wire[0], FRAME_FLAG)
        self.assertEqual(wire[-1], FRAME_FLAG)
        raw = wire[1:-1]
        # 控制字符不能直接出现在线上
        self.assertNotIn(b"\x7e", raw)
        self.assertNotIn(b"\x11", raw)
        self.assertNotIn(b"\x13", raw)
        frame = decode_frame(raw)
        self.assertEqual(frame.ftype, F_DATA)
        self.assertEqual(frame.session, 0x12345678)
        self.assertEqual(frame.seq, 7)
        self.assertEqual(frame.value, 4096)
        self.assertEqual(frame.payload, payload)

    def test_crc_failure(self):
        wire = bytearray(encode_frame(F_DATA, 1, 2, 3, b"hello" * 50))
        wire[len(wire) // 2] ^= 0x01
        with self.assertRaises(DpuartFrameError):
            decode_frame(bytes(wire[1:-1]))

    def test_find_start_request(self):
        wire = encode_frame(
            F_START, 0x1234, seq=512, value=4,
            payload=b"a.bin\0" + b"0" * 64,
        )
        data = b"noise" + wire + b"tail"
        self.assertEqual(find_dpuart_request(data), 5)
        self.assertIsNone(find_dpuart_request(b"noise"))
        # 只有完整且 CRC 正确的 START 帧才算请求
        self.assertIsNone(find_dpuart_request(wire[:-1]))
        self.assertIsNone(find_dpuart_request(wire[:-3]))
        data_frame = encode_frame(F_DATA, 0x1234, seq=1, value=0, payload=b"x")
        self.assertIsNone(find_dpuart_request(data_frame))

    def test_stream_parser_multiple_frames(self):
        wire = (
            encode_frame(F_START, 5, seq=512, value=1000, payload=b"a.bin\0" + b"0" * 64)
            + encode_frame(F_END, 5, value=1000)
        )
        io = DpuartFrameIO(BytesReader(wire))
        first = io.read_frame(1.0)
        second = io.read_frame(1.0)
        self.assertEqual(first.ftype, F_START)
        self.assertEqual(first.payload.split(b"\0")[0], b"a.bin")
        self.assertEqual(second.ftype, F_END)
        self.assertIsNone(io.read_frame(0.05))


class TestDpuartTransfer(unittest.TestCase):
    def setUp(self):
        self.dir = make_temp_dir()
        self.out = self.dir / "out"
        self.out.mkdir()

    def tearDown(self):
        remove_temp_dir(self.dir)

    def test_basic_and_packet_sizes(self):
        source = self.dir / "data.bin"
        source.write_bytes(os.urandom(200_000))
        for packet_size in (128, 512, 2048, 4096, 16384):
            with self.subTest(packet_size=packet_size):
                out = self.dir / f"out_{packet_size}"
                out.mkdir()
                rx, tx = run_pair(
                    lambda s, out=out: DpuartReceiver(
                        s, str(out), start_timeout=5
                    ),
                    lambda s, packet_size=packet_size: DpuartSender(
                        s,
                        str(source),
                        packet_size=packet_size,
                        start_timeout=5,
                        ack_timeout=2,
                        session_id=0xD00A,
                    ),
                    timeout=60,
                )
                target = out / source.name
                self.assertTrue(target.exists())
                self.assertEqual(sha256(target), sha256(source))
                self.assertEqual(rx.bytes_transferred, source.stat().st_size)
                self.assertEqual(tx.bytes_transferred, source.stat().st_size)
                self.assertEqual(rx.frame_errors, 0)
                self.assertEqual(tx.frame_errors, 0)

    def test_remote_cancel_during_start_handshake(self):
        """接收端在 START 握手阶段取消，发送方不能一直等到超时。"""
        source = self.dir / "handshake_cancel.bin"
        source.write_bytes(os.urandom(1024))
        stream = BytesReader(encode_frame(F_CANCEL, 0xCAFE))
        sender = DpuartSender(
            stream, str(source), session_id=0xCAFE,
            start_timeout=5.0, ack_timeout=1.0,
        )
        with self.assertRaises(TransferCancelled):
            sender.run()
        self.assertTrue(sender.remote_cancelled)

    def test_edge_sizes(self):
        source = self.dir / "edge.bin"
        for size in (0, 1, 127, 128, 4095, 4096, 4097):
            with self.subTest(size=size):
                source.write_bytes(os.urandom(size))
                out = self.dir / f"edge_{size}"
                out.mkdir()
                run_pair(
                    lambda s, out=out: DpuartReceiver(
                        s, str(out), start_timeout=5
                    ),
                    lambda s: DpuartSender(
                        s, str(source), packet_size=512,
                        start_timeout=5, ack_timeout=2, session_id=0xE0E0,
                    ),
                    timeout=60,
                )
                self.assertEqual(
                    (out / source.name).read_bytes(), source.read_bytes()
                )

    def test_packet_size_is_honored(self):
        source = self.dir / "tap.bin"
        source.write_bytes(os.urandom(30_000))
        packet_size = 1024
        pipe = MemoryPipe()
        receiver = DpuartReceiver(pipe.a, str(self.out), start_timeout=5)
        tap = TapStream(pipe.b)
        sender = DpuartSender(
            tap, str(source), packet_size=packet_size,
            start_timeout=5, ack_timeout=2, session_id=0x5151,
        )
        pair = _Pair(receiver, sender).start()
        pair.join()
        frames = _parse_all(self, bytes(tap.writes))
        data_frames = [frame for frame in frames if frame.ftype == F_DATA]
        self.assertTrue(data_frames)
        self.assertLessEqual(max(len(f.payload) for f in data_frames), packet_size)
        self.assertIn(packet_size, [len(f.payload) for f in data_frames])
        start = next(f for f in frames if f.ftype == F_START)
        self.assertEqual(start.seq, packet_size)

    def test_corrupted_data_frame_is_retransmitted(self):
        source = self.dir / "corrupt.bin"
        source.write_bytes(b"A" * 50_000)
        pipe = MemoryPipe()
        receiver = DpuartReceiver(pipe.a, str(self.out), start_timeout=5)
        stream = CorruptingStream(pipe.b)
        sender = DpuartSender(
            stream, str(source), packet_size=1024,
            start_timeout=5, ack_timeout=2, session_id=0xC0DE,
        )
        pair = _Pair(receiver, sender).start()
        rx, tx = pair.join()
        self.assertTrue(stream.corrupted)
        self.assertGreaterEqual(rx.frame_errors, 1)
        self.assertEqual((self.out / source.name).read_bytes(), source.read_bytes())

    def test_bad_file_hash_is_rejected(self):
        script = (
            encode_frame(
                F_START, 1, seq=512, value=0,
                payload=b"bad.bin\0" + b"0" * 64,
            )
            + encode_frame(F_END, 1, value=0)
        )
        receiver = DpuartReceiver(BytesReader(script), str(self.out),
                                  start_timeout=5)
        with self.assertRaises(TransferError):
            receiver.run()
        self.assertFalse((self.out / "bad.bin").exists())
        self.assertFalse((self.out / "bad.bin.part").exists())

    def test_batch_transfer(self):
        files = []
        for i, size in enumerate((0, 1, 17_000, 5_000, 33_333)):
            path = self.dir / f"batch_{i}.bin"
            path.write_bytes(os.urandom(size))
            files.append(path)
        out = self.dir / "batch_out"
        out.mkdir()
        rx, tx = run_pair(
            lambda s: DpuartReceiver(s, str(out), start_timeout=5),
            lambda s: DpuartSender(
                s, paths=[str(p) for p in files], packet_size=1024,
                start_timeout=5, ack_timeout=2, session_id=0xB47C,
            ),
            timeout=60,
        )
        self.assertEqual(len(rx.files), len(files))
        self.assertEqual(len(tx.files), len(files))
        self.assertEqual(rx.bytes_transferred, sum(p.stat().st_size for p in files))
        self.assertEqual(tx.bytes_transferred, sum(p.stat().st_size for p in files))
        for path in files:
            self.assertEqual((out / path.name).read_bytes(), path.read_bytes())
        self.assertEqual(rx.frame_errors, 0)
        self.assertEqual(tx.frame_errors, 0)

    def test_pause_disconnect_resume(self):
        source = self.dir / "pause.bin"
        source.write_bytes(b"A" * 200_000)
        second = self.dir / "pause2.bin"
        second.write_bytes(b"B" * 60_000)
        out = self.dir / "paused_out"
        out.mkdir()
        pipe = MemoryPipe()
        sender_stream = PauseTriggerStream(pipe.b, None)
        sender = DpuartSender(
            sender_stream, paths=[str(source), str(second)], packet_size=512,
            start_timeout=5, ack_timeout=2, session_id=0xCAFE,
        )
        # 第一个数据帧发出后请求暂停；该回调在发送线程里触发
        sender_stream.on_first_data = sender.request_pause
        receiver_stream = SwitchableStream(pipe.a)
        receiver = DpuartReceiver(receiver_stream, str(out), start_timeout=5)
        pair = _Pair(receiver, sender).start()
        pair.wait_paused()
        # 两端都确认暂停；此时模拟真正断开串口
        sender_stream.set_open(False)
        receiver_stream.set_open(False)
        writes = sender_stream.write_count
        time.sleep(0.35)
        self.assertFalse(pair.errors)
        self.assertNotIn("tx", pair.results)
        self.assertNotIn("rx", pair.results)
        self.assertEqual(sender_stream.write_count, writes)
        # 尚未重新连接就点“继续”：应等待串口重新打开，而不是失败
        sender.request_resume()
        time.sleep(0.3)
        self.assertFalse(pair.errors)
        self.assertNotIn("tx", pair.results)
        sender_stream.set_open(True)
        receiver_stream.set_open(True)
        rx, tx = pair.join()
        self.assertEqual((out / source.name).read_bytes(), source.read_bytes())
        self.assertEqual((out / second.name).read_bytes(), second.read_bytes())
        self.assertEqual(len(rx.files), 2)
        self.assertEqual(len(tx.files), 2)
        self.assertIn(F_PAUSE, sender_stream.seen_types)
        self.assertIn(F_PAUSE_ACK, receiver_stream.seen_types)
        self.assertIn(F_RESUME, sender_stream.seen_types)
        self.assertIn(F_RESUME_ACK, receiver_stream.seen_types)
        self.assertFalse(sender.disconnect_safe)


def _parse_all(test, data: bytes):
    io = DpuartFrameIO(BytesReader(data))
    frames = []
    while True:
        try:
            frame = io.read_frame(0.02)
        except DpuartFrameError:
            break
        if frame is None:
            break
        frames.append(frame)
    return frames


if __name__ == "__main__":
    unittest.main(verbosity=2)
