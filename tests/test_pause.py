"""暂停/继续的协议级测试。"""

import os
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))
sys.path.insert(0, str(BASE / "libs"))

from serialtransfer.core.common import TransferCancelled, TransferResult
from serialtransfer.core.pipe import MemoryPipe
from serialtransfer.core.protocols import kermit, xmodem, ymodem, zmodem
from serialtransfer.core.protocols.ascii import BinarySender
from serialtransfer.core.protocols.base import TransferSession
from serialtransfer.core.protocols.kermit import KermitReceiver, KermitSender
from serialtransfer.core.protocols.xmodem import XmodemReceiver, XmodemSender
from serialtransfer.core.protocols.ymodem import YmodemReceiver, YmodemSender
from serialtransfer.core.protocols.zmodem import ZmodemReceiver, ZmodemSender
from tests.tmpdir import make_temp_dir, remove_temp_dir


class RecordingStream:
    def __init__(self) -> None:
        self.data = bytearray()

    def write(self, data: bytes) -> None:
        self.data.extend(data)

    def read(self, max_bytes: int, timeout: float) -> bytes:
        time.sleep(min(timeout, 0.01))
        return b""

    def flush_input(self) -> None:
        self.data.clear()


def run_pair_paused(receiver_factory, sender_factory, hold: float = 0.8, timeout: float = 20.0):
    """启动一对会话；发送端开始前就请求暂停，确认进度停住后再继续。"""
    pipe = MemoryPipe()
    receiver = receiver_factory(pipe.a)
    sender = sender_factory(pipe.b)
    entered = threading.Event()
    original_wait = sender._wait_if_paused

    def wait_for_pause(keepalive=None):
        entered.set()
        return original_wait(keepalive)

    sender._wait_if_paused = wait_for_pause
    sender.request_pause()
    results, errors = {}, {}

    def runner(name, session):
        try:
            results[name] = session.run()
        except BaseException as exc:  # noqa: BLE001 - 测试里转成断言
            errors[name] = exc

    t_rx = threading.Thread(target=runner, args=("rx", receiver), daemon=True)
    t_tx = threading.Thread(target=runner, args=("tx", sender), daemon=True)
    t_rx.start()
    t_tx.start()
    try:
        # 发送端在第一个数据单元确认后应进入暂停点，并在暂停点等待。
        if not entered.wait(5.0):
            raise AssertionError("发送端没有进入暂停点")
        time.sleep(0.2 + hold)
        if "tx" in results or "tx" in errors:
            raise AssertionError("暂停期间发送线程已经结束")
        sender.request_resume()
        t_tx.join(timeout)
        t_rx.join(timeout)
        if t_tx.is_alive() or t_rx.is_alive():
            raise AssertionError("继续后传输线程没有结束")
        if errors:
            name, exc = next(iter(errors.items()))
            raise AssertionError(f"{name} 失败: {exc!r}") from exc
        return results["rx"], results["tx"]
    finally:
        sender.request_cancel()
        receiver.request_cancel()
        pipe.close()


class TestPause(unittest.TestCase):
    def setUp(self):
        self.dir = make_temp_dir()
        self.file = self.dir / "data.bin"
        self.file.write_bytes(os.urandom(200_000))
        self.out = self.dir / "out"
        self.out.mkdir()

    def tearDown(self):
        remove_temp_dir(self.dir)

    def test_receiver_cannot_pause(self):
        receiver = ZmodemReceiver(None, str(self.out))
        self.assertFalse(receiver.request_pause())
        self.assertFalse(receiver.paused)

    def test_zmodem_sender_pause(self):
        with mock.patch.object(zmodem, "HEADER_TIMEOUT", 0.25), mock.patch.object(
            ZmodemSender, "pause_keepalive_interval", 0.05
        ):
            rx, tx = run_pair_paused(
                lambda s: ZmodemReceiver(s, str(self.out), start_timeout=10),
                lambda s: ZmodemSender(s, [str(self.file)], handshake_timeout=10),
            )
        target = self.out / self.file.name
        self.assertTrue(target.exists())
        self.assertEqual(target.read_bytes(), self.file.read_bytes())
        self.assertGreaterEqual(tx.bytes_transferred, self.file.stat().st_size)
        # 暂停期间只按对端请求放行单个字节，不应产生错位帧。
        self.assertEqual(rx.frame_errors, 0)

    def test_xmodem_sender_pause(self):
        # XMODEM 不带文件大小，接收端会用 0x1A 补齐最后一块；这里用整块大小的文件。
        source = self.dir / "x.bin"
        source.write_bytes(os.urandom(1024 * 200))
        with mock.patch.object(xmodem, "BLOCK_TIMEOUT", 0.25), mock.patch.object(
            XmodemSender, "pause_keepalive_interval", 0.05
        ):
            rx, tx = run_pair_paused(
                lambda s: XmodemReceiver(s, str(self.out), start_timeout=10),
                lambda s: XmodemSender(
                    s, str(source), block_size=1024, use_crc=True, start_timeout=10
                ),
            )
        target = self.out / "xmodem_received.bin"
        self.assertTrue(target.exists())
        self.assertEqual(target.read_bytes(), source.read_bytes())
        self.assertGreaterEqual(tx.bytes_transferred, source.stat().st_size)

    def test_ymodem_sender_pause(self):
        with mock.patch.object(ymodem, "BLOCK_TIMEOUT", 0.25), mock.patch.object(
            YmodemSender, "pause_keepalive_interval", 0.05
        ):
            rx, tx = run_pair_paused(
                lambda s: YmodemReceiver(s, str(self.out), start_timeout=10),
                lambda s: YmodemSender(s, [str(self.file)], start_timeout=10),
            )
        target = self.out / self.file.name
        self.assertTrue(target.exists())
        self.assertEqual(target.read_bytes(), self.file.read_bytes())
        self.assertGreaterEqual(tx.bytes_transferred, self.file.stat().st_size)

    def test_kermit_sender_pause(self):
        # 接收端等待数据包的超时设得很短：发送端必须在暂停期间主动重发
        # 最后一个已确认的数据包，否则 0.5 秒后就会报超时。
        with mock.patch.object(KermitSender, "pause_keepalive_interval", 0.05):
            rx, tx = run_pair_paused(
                lambda s: KermitReceiver(s, str(self.out), start_timeout=0.5),
                lambda s: KermitSender(s, [str(self.file)]),
            )
        target = self.out / self.file.name
        self.assertTrue(target.exists())
        self.assertEqual(target.read_bytes(), self.file.read_bytes())
        self.assertGreaterEqual(tx.bytes_transferred, self.file.stat().st_size)

    def test_binary_sender_pause(self):
        stream = RecordingStream()
        sender = BinarySender(stream, str(self.file))
        sender.request_pause()
        errors = []

        def runner():
            try:
                sender.run()
            except BaseException as exc:  # noqa: BLE001 - 测试里转成断言
                errors.append(exc)

        thread = threading.Thread(target=runner, daemon=True)
        thread.start()
        time.sleep(0.25)
        self.assertTrue(thread.is_alive())
        self.assertEqual(len(stream.data), 0)
        sender.request_resume()
        thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertFalse(errors)
        self.assertEqual(bytes(stream.data), self.file.read_bytes())
        self.assertGreaterEqual(sender.paused_seconds, 0.2)

    def test_cancel_while_paused(self):
        stream = RecordingStream()
        sender = BinarySender(stream, str(self.file))
        sender.request_pause()
        errors = []

        def runner():
            try:
                sender.run()
            except BaseException as exc:  # noqa: BLE001 - 测试里转成断言
                errors.append(exc)

        thread = threading.Thread(target=runner, daemon=True)
        thread.start()
        time.sleep(0.15)
        sender.request_cancel()
        thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], TransferCancelled)


class TestPauseApi(unittest.TestCase):
    def test_pause_resume_and_duration(self):
        class Waiting(TransferSession):
            supports_pause = True

            def run(self):
                self._wait_if_paused()
                return TransferResult([], 0, "完成")

        session = Waiting(None)
        self.assertTrue(session.request_pause())
        self.assertFalse(session.request_pause())
        self.assertTrue(session.paused)

        result = {}

        def runner():
            result["value"] = session.run()

        thread = threading.Thread(target=runner, daemon=True)
        thread.start()
        time.sleep(0.2)
        session.request_resume()
        thread.join(2)
        self.assertFalse(thread.is_alive())
        self.assertEqual(result["value"].message, "完成")
        self.assertGreaterEqual(session.paused_seconds, 0.15)
        self.assertFalse(session.paused)


if __name__ == "__main__":
    unittest.main(verbosity=2)
