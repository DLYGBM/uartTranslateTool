import os
import sys
import threading
import time
import unittest
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))
sys.path.insert(0, str(BASE / "libs"))

from serialtransfer.core.pipe import MemoryPipe
from serialtransfer.core.protocols.ascii import AsciiSender, BinarySender, RawReceiver
from tests.tmpdir import make_temp_dir, remove_temp_dir


class TestAscii(unittest.TestCase):
    def setUp(self):
        self.dir = make_temp_dir()

    def tearDown(self):
        remove_temp_dir(self.dir)

    def test_ascii_crlf(self):
        path = self.dir / "a.txt"
        path.write_bytes(b"line1\nline2\n")
        pipe = MemoryPipe()
        sender = AsciiSender(pipe.b, str(path), newline="crlf")
        sender.run()
        data = b""
        while True:
            chunk = pipe.a.read(1024, 0.1)
            if not chunk:
                break
            data += chunk
        self.assertEqual(data, b"line1\r\nline2\r\n")

    def test_binary(self):
        payload = os.urandom(5000)
        path = self.dir / "b.bin"
        path.write_bytes(payload)
        pipe = MemoryPipe()
        BinarySender(pipe.b, str(path)).run()
        data = b""
        while True:
            chunk = pipe.a.read(4096, 0.1)
            if not chunk:
                break
            data += chunk
        self.assertEqual(data, payload)

    def test_raw_receive_stop(self):
        pipe = MemoryPipe()
        cancel = threading.Event()
        session = RawReceiver(pipe.a, str(self.dir), "raw.bin", cancel=cancel)
        result = {}

        def run():
            result["r"] = session.run()

        thread = threading.Thread(target=run)
        thread.start()
        pipe.b.write(b"hello\x00world")
        time.sleep(0.2)
        cancel.set()
        thread.join(5)
        self.assertTrue((self.dir / "raw.bin").exists())
        self.assertEqual((self.dir / "raw.bin").read_bytes(), b"hello\x00world")
        self.assertIn("r", result)


if __name__ == "__main__":
    unittest.main(verbosity=2)
