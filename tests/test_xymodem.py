import os
import sys
import unittest
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))
sys.path.insert(0, str(BASE / "libs"))

from serialtransfer.core.protocols.xmodem import XmodemReceiver, XmodemSender
from serialtransfer.core.protocols.ymodem import YmodemReceiver, YmodemSender
from tests.tmpdir import make_temp_dir, remove_temp_dir
from tests.tutil import run_pair, sha256


class TestXmodem(unittest.TestCase):
    def setUp(self):
        self.dir = make_temp_dir()
        self.data = os.urandom(5000)
        self.src = self.dir / "source.bin"
        self.src.write_bytes(self.data)

    def tearDown(self):
        remove_temp_dir(self.dir)

    def test_128_crc(self):
        out = self.dir / "out"
        out.mkdir()
        rx, tx = run_pair(
            lambda s: XmodemReceiver(s, str(out), "recv.bin", start_timeout=10),
            lambda s: XmodemSender(s, str(self.src), block_size=128, start_timeout=10),
        )
        received = (out / "recv.bin").read_bytes()
        self.assertEqual(received[: len(self.data)], self.data)
        self.assertTrue(all(b == 0x1A for b in received[len(self.data):]))
        self.assertEqual(rx.bytes_transferred, len(received))

    def test_1k(self):
        out = self.dir / "out1k"
        out.mkdir()
        run_pair(
            lambda s: XmodemReceiver(s, str(out), "recv.bin", start_timeout=10),
            lambda s: XmodemSender(s, str(self.src), block_size=1024, start_timeout=10),
        )
        received = (out / "recv.bin").read_bytes()
        self.assertEqual(received[: len(self.data)], self.data)


class TestYmodem(unittest.TestCase):
    def setUp(self):
        self.dir = make_temp_dir()
        self.files = []
        for i, size in enumerate((0, 3000, 100000)):
            p = self.dir / f"file{i}.bin"
            p.write_bytes(os.urandom(size))
            self.files.append(p)

    def tearDown(self):
        remove_temp_dir(self.dir)

    def test_batch(self):
        out = self.dir / "out"
        out.mkdir()
        rx, tx = run_pair(
            lambda s: YmodemReceiver(s, str(out), start_timeout=10),
            lambda s: YmodemSender(s, [str(p) for p in self.files], start_timeout=10),
            timeout=60,
        )
        self.assertEqual(len(rx.files), 3)
        for src in self.files:
            dst = out / src.name
            self.assertTrue(dst.exists(), dst)
            self.assertEqual(sha256(src), sha256(dst), src.name)


if __name__ == "__main__":
    unittest.main(verbosity=2)
