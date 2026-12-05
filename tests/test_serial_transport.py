import sys
import threading
import time
import unittest
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))
sys.path.insert(0, str(BASE / "libs"))

from serialtransfer.core.serial_transport import (
    MAX_BAUDRATE,
    MIN_BAUDRATE,
    STANDARD_BAUDRATES,
    SerialTransport,
    validate_baudrate,
)


class FakeSerial:
    """只实现读取线程需要的接口。"""

    is_open = True

    def __init__(self, chunks):
        self.chunks = list(chunks)
        self.in_waiting = len(self.chunks[0]) if self.chunks else 0
        self.read_sizes = []

    def read(self, size):
        self.read_sizes.append(size)
        if not self.chunks:
            time.sleep(0.005)
            return b""
        data = self.chunks.pop(0)[:size]
        self.in_waiting = len(self.chunks[0]) if self.chunks else 0
        return data


class TestBaudrate(unittest.TestCase):
    def test_limits(self):
        self.assertEqual(MIN_BAUDRATE, 300)
        self.assertEqual(MAX_BAUDRATE, 15_000_000)
        self.assertEqual(STANDARD_BAUDRATES[-1], 15_000_000)

    def test_list_is_sorted_and_contains_9m(self):
        """下拉框按从小到大排列，且包含 9 Mbps（CH347 常用档位）。"""
        self.assertEqual(list(STANDARD_BAUDRATES), sorted(STANDARD_BAUDRATES))
        self.assertIn(9_000_000, STANDARD_BAUDRATES)
        self.assertIn(8_000_000, STANDARD_BAUDRATES)

    def test_accepts_15m(self):
        self.assertEqual(validate_baudrate(15_000_000), 15_000_000)
        self.assertEqual(validate_baudrate(300), 300)

    def test_rejects_out_of_range(self):
        with self.assertRaises(ValueError):
            validate_baudrate(15_000_001)
        with self.assertRaises(ValueError):
            validate_baudrate(299)


class TestSerialReader(unittest.TestCase):
    def test_reads_only_available_bytes(self):
        """有 10 字节就只读 10 字节，不能 read(4096) 等满 20ms。"""
        fake = FakeSerial([b"a" * 10, b"b" * 3])
        transport = SerialTransport()
        transport._ser = fake
        thread = threading.Thread(target=transport._read_loop, daemon=True)
        thread.start()
        deadline = time.monotonic() + 2.0
        while len(transport._rx) < 13 and time.monotonic() < deadline:
            time.sleep(0.01)
        transport._stop.set()
        thread.join(timeout=1.0)
        self.assertFalse(thread.is_alive())
        self.assertEqual(fake.read_sizes[:2], [10, 3])
        self.assertNotIn(4096, fake.read_sizes)
        self.assertEqual(bytes(transport._rx), b"a" * 10 + b"b" * 3)


if __name__ == "__main__":
    unittest.main(verbosity=2)

