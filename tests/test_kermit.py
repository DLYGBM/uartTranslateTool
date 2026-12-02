import os
import sys
import threading
import time
import unittest
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))
sys.path.insert(0, str(BASE / "libs"))

from serialtransfer.core.common import TransferCancelled
from serialtransfer.core.pipe import MemoryPipe
from serialtransfer.core.protocols.kermit import (
    KermitReceiver,
    KermitSender,
    make_packet,
    parse_packet,
    encode_data,
    decode_data,
)
from tests.tmpdir import make_temp_dir, remove_temp_dir
from tests.tutil import run_pair, sha256


class TestKermit(unittest.TestCase):
    def setUp(self):
        self.dir = make_temp_dir()
        self.files = []
        for i, size in enumerate((0, 1, 1000, 20000)):
            p = self.dir / f"k{i}.bin"
            p.write_bytes(os.urandom(size))
            self.files.append(p)

    def tearDown(self):
        remove_temp_dir(self.dir)

    def test_packet_roundtrip(self):
        payload = bytes(range(32, 72))
        packet = make_packet(5, "D", payload)
        parsed = parse_packet(packet[1:-1])
        self.assertIsNotNone(parsed)
        seq, ptype, data = parsed
        self.assertEqual((seq, ptype), (5, "D"))
        self.assertEqual(decode_data(data), payload)
        self.assertEqual(decode_data(encode_data(payload)), payload)

    def test_receiver_cancel_interrupts_wait(self):
        """等待发送方时点取消必须立即结束，而不是卡到 start_timeout。"""
        pipe = MemoryPipe()
        out = self.dir / "cancel_out"
        receiver = KermitReceiver(pipe.a, str(out), start_timeout=30)
        outcome = []

        def run():
            try:
                receiver.run()
            except TransferCancelled:
                outcome.append("cancelled")
            except BaseException as exc:  # noqa: BLE001
                outcome.append(repr(exc))

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        time.sleep(0.1)
        receiver.request_cancel()
        thread.join(timeout=2.0)
        self.assertFalse(thread.is_alive(), "取消后接收线程仍在运行")
        self.assertEqual(outcome, ["cancelled"])

    def test_batch(self):
        out = self.dir / "out"
        out.mkdir()
        rx, tx = run_pair(
            lambda s: KermitReceiver(s, str(out), start_timeout=20),
            lambda s: KermitSender(s, [str(p) for p in self.files]),
            timeout=120,
        )
        self.assertEqual(len(rx.files), len(self.files))
        for src in self.files:
            dst = out / src.name
            self.assertEqual(sha256(src), sha256(dst), src.name)


if __name__ == "__main__":
    unittest.main(verbosity=2)
