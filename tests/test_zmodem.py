import os
import sys
import time
import unittest
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))
sys.path.insert(0, str(BASE / "libs"))

from serialtransfer.core.common import format_transfer_summary
from serialtransfer.core.pipe import MemoryPipe
from serialtransfer.core.protocols.zmodem import (
    MAX_WIRE_FRAME,
    ZCRCW,
    ZDATA,
    ZEOF,
    ZFILE,
    ZFIN,
    ZmodemIO,
    ZmodemReceiver,
    ZmodemSender,
    _u32,
    find_zmodem_request,
    make_hex_header,
    make_subpacket,
    parse_file_info,
    ZRQINIT,
)


class ChunkStream:
    """按指定块大小吐字节的假串口，用来模拟 read 只拿到部分数据。"""

    def __init__(self, data: bytes, first_chunk: int):
        self.data = data
        self.pos = 0
        self.first_chunk = first_chunk
        self.reads = 0

    def write(self, data: bytes) -> None:
        pass

    def read(self, max_bytes: int, timeout: float) -> bytes:
        if self.pos >= len(self.data):
            return b""
        self.reads += 1
        size = self.first_chunk if self.reads == 1 else max_bytes
        size = min(size, max_bytes, len(self.data) - self.pos)
        out = self.data[self.pos:self.pos + size]
        self.pos += size
        return out


class ScriptedStream:
    """预置字节流的假串口：接收端按脚本读取，写出的应答全部丢弃。

    接收端是主动方（先发 ZRINIT，再等帧），因此只要把“对端会发的字节”
    按顺序铺好，就能完整驱动一次接收会话。
    """

    def __init__(self, data: bytes):
        self.data = data
        self.pos = 0
        self.written = bytearray()

    def write(self, data: bytes) -> None:
        self.written.extend(data)

    def read(self, max_bytes: int, timeout: float) -> bytes:
        if self.pos >= len(self.data):
            time.sleep(min(timeout, 0.01))
            return b""
        out = self.data[self.pos:self.pos + max_bytes]
        self.pos += len(out)
        return out


from tests.tmpdir import make_temp_dir, remove_temp_dir
from tests.tutil import run_pair, sha256


class TestZmodem(unittest.TestCase):
    def setUp(self):
        self.dir = make_temp_dir()
        self.files = []
        for i, size in enumerate((0, 1, 300, 5000, 200000)):
            p = self.dir / f"z{i}.bin"
            p.write_bytes(os.urandom(size))
            self.files.append(p)

    def tearDown(self):
        remove_temp_dir(self.dir)

    def test_frame_shrinks_for_escaped_data(self):
        """4KB 全 0x00 转义后会翻倍，必须自动缩短到驱动缓冲以内。"""
        sender = ZmodemSender(MemoryPipe().a, [str(self.files[0])])
        frame, used = sender._build_data_frame(0, b"\0" * 4096, True)
        self.assertLess(used, 4096)
        self.assertLessEqual(len(frame), MAX_WIRE_FRAME)

        frame, used = sender._build_data_frame(0, b"\xff" * 4096, True)
        self.assertGreater(used, 0)
        self.assertLessEqual(len(frame), MAX_WIRE_FRAME)

    def test_batch(self):
        out = self.dir / "out"
        out.mkdir()
        rx, tx = run_pair(
            lambda s: ZmodemReceiver(s, str(out), start_timeout=10),
            lambda s: ZmodemSender(s, [str(p) for p in self.files], handshake_timeout=10),
            timeout=120,
        )
        self.assertEqual(len(rx.files), len(self.files))
        for src in self.files:
            dst = out / src.name
            self.assertTrue(dst.exists(), dst)
            self.assertEqual(sha256(src), sha256(dst), src.name)
        self.assertEqual(tx.bytes_transferred, sum(p.stat().st_size for p in self.files))
        self.assertEqual(rx.frame_errors, 0)

    def test_receiver_saves_with_alias_name(self):
        """发送端别名应作为接收端文件名，而不是原文件名。"""
        out = self.dir / "alias_out"
        out.mkdir()
        source = self.files[3]
        rx, tx = run_pair(
            lambda s: ZmodemReceiver(s, str(out), start_timeout=10),
            lambda s: ZmodemSender(
                s, [str(source)], handshake_timeout=10,
                names={str(source): "别名文件.bin"},
            ),
            timeout=60,
        )
        self.assertTrue((out / "别名文件.bin").exists())
        self.assertFalse((out / source.name).exists())
        self.assertEqual(sha256(out / "别名文件.bin"), sha256(source))

    def test_auto_command(self):
        """模拟远端 shell：收到 rz 命令后启动接收。"""
        out = self.dir / "out2"
        out.mkdir()
        pipe = None
        from serialtransfer.core.pipe import MemoryPipe
        import threading, time

        pipe = MemoryPipe()
        rx = ZmodemReceiver(pipe.a, str(out), start_timeout=10)
        tx = ZmodemSender(pipe.b, [str(self.files[1])], handshake_timeout=10,
                          remote_command="rz -y")
        results = {}

        def run_rx():
            time.sleep(0.2)
            results["rx"] = rx.run()

        def run_tx():
            results["tx"] = tx.run()

        t1 = threading.Thread(target=run_rx, daemon=True)
        t2 = threading.Thread(target=run_tx, daemon=True)
        t1.start()
        t2.start()
        t1.join(20)
        t2.join(20)
        self.assertIn("rx", results)
        self.assertEqual((out / self.files[1].name).read_bytes(), self.files[1].read_bytes())

    def test_detect(self):
        frame = make_hex_header(ZRQINIT)
        data = b"noise" + frame + b"more"
        found = find_zmodem_request(data)
        self.assertIsNotNone(found)
        self.assertEqual(found[0], 5)
        self.assertEqual(found[1], ZRQINIT)
        self.assertIsNone(find_zmodem_request(b"noise only"))

    def test_hex_terminator_arrives_late(self):
        """头的 CR LF 晚于头部到达时不能被当成子包长度。

        串口一次 read 只返回部分字节时，头读完了而 CR LF 还在路上；
        旧实现直接放弃消费终止符，接下来的 read_subpacket() 会把 0x0D
        当成子包长度 13，整条流错位，表现为对端反复要求重发同一数据段。
        """
        header = make_hex_header(ZDATA, _u32(0))
        sub = make_subpacket(b"A" * 256, ZCRCW, False)
        # 第一次只给到最后一个十六进制字符，CR LF 留到下一次读取
        stream = ChunkStream(header + sub, first_chunk=len(header) - 2)
        io = ZmodemIO(stream)

        hdr = io.read_header(2.0)
        self.assertIsNotNone(hdr)
        self.assertEqual(hdr.htype, ZDATA)

        data, end = io.read_subpacket(2.0)
        self.assertEqual(len(data), 256)
        self.assertEqual(data, b"A" * 256)
        self.assertEqual(end, ZCRCW)

    def test_frame_error_counted(self):
        """一帧 CRC 出错应计一次数据帧错误，重发后仍能收全。"""
        payload = b"A" * 256
        sender = ZmodemSender(MemoryPipe().a, [str(self.files[1])])
        good, _used = sender._build_data_frame(0, payload, False, ZCRCW)

        bad = bytearray(good)
        index = 100  # 落在 256 字节数据区中间，8-bit 直传不会被转义
        self.assertEqual(bad[index], ord("A"))
        bad[index] = ord("@")

        info = b"err.bin\x00256 1700000000 100644 0 0\x00"
        script = (
            make_hex_header(ZFILE, b"\0\0\0\x01")
            + make_subpacket(info, ZCRCW, False)
            + bytes(bad)  # 首帧 CRC 错，接收端应请求重发
            + good
            + make_hex_header(ZEOF, _u32(len(payload)))
            + make_hex_header(ZFIN)
        )
        out = self.dir / "err"
        out.mkdir()
        receiver = ZmodemReceiver(ScriptedStream(script), str(out), start_timeout=5)
        result = receiver.run()

        self.assertEqual(result.frame_errors, 1)
        self.assertEqual((out / "err.bin").read_bytes(), payload)
        self.assertIn("数据帧错误 1 次", format_transfer_summary(result))

    def test_misplaced_frame_counted(self):
        """帧起始偏移对不上（重复帧/错位帧）也应计一次数据帧错误。"""
        payload = b"B" * 256
        sender = ZmodemSender(MemoryPipe().a, [str(self.files[1])])
        good, _used = sender._build_data_frame(0, payload, False, ZCRCW)
        misplaced, _used = sender._build_data_frame(256, payload, False, ZCRCW)

        info = b"offset.bin\x00256 1700000000 100644 0 0\x00"
        script = (
            make_hex_header(ZFILE, b"\0\0\0\x01")
            + make_subpacket(info, ZCRCW, False)
            + misplaced  # 期望偏移 0，却收到 256
            + good
            + make_hex_header(ZEOF, _u32(len(payload)))
            + make_hex_header(ZFIN)
        )
        out = self.dir / "offset"
        out.mkdir()
        receiver = ZmodemReceiver(ScriptedStream(script), str(out), start_timeout=5)
        result = receiver.run()

        self.assertEqual(result.frame_errors, 1)
        self.assertEqual((out / "offset.bin").read_bytes(), payload)

    def test_parse_info(self):
        name, size = parse_file_info(b"hello.bin\x00123 1700000000 100644 0 0\x00")
        self.assertEqual(name, "hello.bin")
        self.assertEqual(size, 123)


if __name__ == "__main__":
    unittest.main(verbosity=2)
