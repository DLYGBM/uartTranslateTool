import os
import sys
import unittest
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))
sys.path.insert(0, str(BASE / "libs"))

from serialtransfer.core.pipe import MemoryPipe
from serialtransfer.core.protocols.zmodem import (
    MAX_WIRE_FRAME,
    ZmodemReceiver,
    ZmodemSender,
    find_zmodem_request,
    make_hex_header,
    parse_file_info,
    ZRQINIT,
)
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

    def test_parse_info(self):
        name, size = parse_file_info(b"hello.bin\x00123 1700000000 100644 0 0\x00")
        self.assertEqual(name, "hello.bin")
        self.assertEqual(size, 123)


if __name__ == "__main__":
    unittest.main(verbosity=2)
