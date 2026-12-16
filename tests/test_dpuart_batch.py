"""DPUART 多会话：暂停一个文件时仍可发送其他文件。"""

import os
import sys
import threading
import time
import unittest
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))
sys.path.insert(0, str(BASE / "libs"))

from serialtransfer.core.common import TransferCancelled, file_key
from serialtransfer.core.pipe import MemoryPipe
from serialtransfer.core.protocols.dpuart import DpuartReceiver, DpuartSender
from serialtransfer.core.protocols.dpuart_batch import (
    DpuartBatchReceiver,
    DpuartBatchSender,
)
from tests.tmpdir import make_temp_dir, remove_temp_dir
from tests.tutil import run_pair, sha256


class SlowingStream:
    """给每次写入加一点延迟，保证测试来得及在文件传输中暂停。"""

    def __init__(self, inner, delay: float = 0.001) -> None:
        self.inner = inner
        self.delay = delay

    def write(self, data: bytes) -> None:
        time.sleep(self.delay)
        self.inner.write(data)

    def read(self, max_bytes: int, timeout: float) -> bytes:
        return self.inner.read(max_bytes, timeout)

    def flush_input(self) -> None:
        self.inner.flush_input()


def _wait(predicate, timeout=15.0, message="等待状态超时"):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.01)
    raise AssertionError(message)


class TestDpuartMultiSession(unittest.TestCase):
    def setUp(self):
        self.dir = make_temp_dir()
        self.out = self.dir / "out"
        self.out.mkdir()

    def tearDown(self):
        remove_temp_dir(self.dir)

    def test_pause_one_file_and_send_another(self):
        """暂停文件 A 后，B 应在新会话里继续发送；随后可以恢复 A。"""
        first = self.dir / "paused_a.bin"
        second = self.dir / "other_b.bin"
        first.write_bytes(os.urandom(300_000))
        second.write_bytes(os.urandom(50_000))
        key_a = file_key(str(first))
        key_b = file_key(str(second))

        pipe = MemoryPipe()
        sender_stream = SlowingStream(pipe.b)
        sender = DpuartBatchSender(
            sender_stream, paths=[str(first), str(second)],
            packet_size=1024, start_timeout=5, ack_timeout=2,
        )
        receiver = DpuartBatchReceiver(
            pipe.a, str(self.out), start_timeout=5, idle_grace=0.3,
        )
        results = {}
        errors = {}
        threads = []

        def runner(name, session):
            try:
                results[name] = session.run()
            except BaseException as exc:  # noqa: BLE001
                errors[name] = exc

        for name, session in (("rx", receiver), ("tx", sender)):
            thread = threading.Thread(
                target=runner, args=(name, session), daemon=True
            )
            thread.start()
            threads.append(thread)

        try:
            _wait(
                lambda: sender.job_states().get(key_a, {}).get("transferred", 0) > 0,
                message="A 没有开始发送",
            )
            self.assertTrue(sender.pause_file(str(first)))
            _wait(
                lambda: sender.job_states().get(key_a, {}).get("state") == "paused",
                message="A 没有进入暂停",
            )
            # A 暂停后 B 作为独立会话开始并完成
            _wait(
                lambda: sender.job_states().get(key_b, {}).get("state") == "done",
                message="B 没有在 A 暂停时完成",
            )
            self.assertEqual(
                sender.job_states().get(key_a, {}).get("state"), "paused"
            )
            self.assertEqual(
                (self.out / second.name).read_bytes(), second.read_bytes()
            )
            self.assertFalse((self.out / first.name).exists())
            self.assertTrue((self.out / (first.name + ".part")).exists())

            self.assertTrue(sender.resume_file(str(first)))
            _wait(
                lambda: all(
                    info["state"] in ("done", "failed", "cancelled")
                    for info in sender.job_states().values()
                ),
                message="恢复 A 后队列没有结束",
            )
            for thread in threads:
                thread.join(10)
            self.assertFalse(errors, errors)
            self.assertEqual(
                (self.out / first.name).read_bytes(), first.read_bytes()
            )
            self.assertEqual(
                (self.out / second.name).read_bytes(), second.read_bytes()
            )
            self.assertEqual(len(results["rx"].files), 2)
            self.assertEqual(len(results["tx"].files), 2)
            self.assertEqual(results["tx"].bytes_transferred, 350_000)
            self.assertEqual(results["rx"].bytes_transferred, 350_000)
            self.assertEqual(results["tx"].frame_errors, 0)
            self.assertEqual(results["rx"].frame_errors, 0)
        finally:
            if any(thread.is_alive() for thread in threads):
                sender.request_cancel()
                receiver.request_cancel()
                for thread in threads:
                    thread.join(2.0)
            pipe.close()

    def test_cancel_marks_queued_jobs_cancelled(self):
        """整批取消后，尚未启动的排队文件也要变成已取消。"""
        files = []
        for index, size in enumerate((200_000, 50_000, 20_000)):
            path = self.dir / f"cancel_{index}.bin"
            path.write_bytes(os.urandom(size))
            files.append(path)
        pipe = MemoryPipe()
        sender = DpuartBatchSender(
            SlowingStream(pipe.b), paths=[str(path) for path in files],
            packet_size=1024, start_timeout=5, ack_timeout=2,
        )
        receiver = DpuartBatchReceiver(
            pipe.a, str(self.out), start_timeout=5, idle_grace=0.2,
        )
        errors = {}
        threads = []

        def runner(name, session):
            try:
                session.run()
            except BaseException as exc:  # noqa: BLE001
                errors[name] = exc

        for name, session in (("rx", receiver), ("tx", sender)):
            thread = threading.Thread(
                target=runner, args=(name, session), daemon=True
            )
            thread.start()
            threads.append(thread)
        try:
            _wait(
                lambda: sender.job_states().get(file_key(str(files[0])), {})
                .get("transferred", 0) > 0,
                message="取消测试文件没有开始发送",
            )
            sender.request_cancel()
            for thread in threads:
                thread.join(10)
            self.assertIsInstance(errors.get("tx"), TransferCancelled)
            states = {
                info["state"] for info in sender.job_states().values()
            }
            self.assertTrue(
                states <= {"done", "failed", "cancelled"}, states
            )
            self.assertIn("cancelled", states)
        finally:
            sender.request_cancel()
            receiver.request_cancel()
            for thread in threads:
                if thread.is_alive():
                    thread.join(2.0)
            pipe.close()

    def test_receiver_cancel_stops_whole_batch_and_allows_restart(self):
        """接收端取消一个会话后，发送端必须终止整批并重置，之后还能再发。"""
        first = self.dir / "remote_cancel_a.bin"
        second = self.dir / "remote_cancel_b.bin"
        first.write_bytes(os.urandom(300_000))
        second.write_bytes(os.urandom(50_000))
        key_a = file_key(str(first))
        key_b = file_key(str(second))
        pipe = MemoryPipe()
        sender = DpuartBatchSender(
            SlowingStream(pipe.b), paths=[str(first), str(second)],
            packet_size=1024, start_timeout=5, ack_timeout=2,
        )
        receiver = DpuartBatchReceiver(
            pipe.a, str(self.out), start_timeout=5, idle_grace=0.2,
        )
        results = {}
        errors = {}
        threads = []

        def runner(name, session):
            try:
                results[name] = session.run()
            except BaseException as exc:  # noqa: BLE001
                errors[name] = exc

        for name, session in (("rx", receiver), ("tx", sender)):
            thread = threading.Thread(
                target=runner, args=(name, session), daemon=True
            )
            thread.start()
            threads.append(thread)
        try:
            _wait(
                lambda: sender.job_states().get(key_a, {})
                .get("transferred", 0) > 0,
                message="取消测试文件没有开始发送",
            )
            receiver.request_cancel()
            for thread in threads:
                thread.join(10)
            self.assertFalse(threads[0].is_alive())
            self.assertFalse(threads[1].is_alive())
            self.assertIsInstance(errors.get("tx"), TransferCancelled)
            self.assertTrue(sender.remote_cancelled)
            states = {
                key: info["state"]
                for key, info in sender.job_states().items()
            }
            self.assertEqual(states.get(key_a), "cancelled")
            # 第二个文件还没启动，也必须一起取消，不能继续排队或等待对端
            self.assertEqual(states.get(key_b), "cancelled")
            self.assertTrue(
                all(state in ("done", "failed", "cancelled")
                    for state in states.values())
            )
            self.assertEqual(results.get("rx"), None)
        finally:
            sender.request_cancel()
            receiver.request_cancel()
            for thread in threads:
                if thread.is_alive():
                    thread.join(2.0)
            pipe.close()

        # 取消后建立新的发送/接收会话，确认同一条链路仍可继续传输。
        restart = self.dir / "remote_cancel_restart.bin"
        restart.write_bytes(os.urandom(20_000))
        new_rx, new_tx = run_pair(
            lambda stream: DpuartBatchReceiver(
                stream, str(self.out), start_timeout=5, idle_grace=0.2
            ),
            lambda stream: DpuartBatchSender(
                stream, paths=[str(restart)], packet_size=1024,
                start_timeout=5, ack_timeout=2,
            ),
            timeout=30,
        )
        self.assertEqual(new_rx.files, [str(self.out / restart.name)])
        self.assertEqual(new_tx.files, [str(restart)])
        self.assertFalse((self.out / (restart.name + ".part")).exists())

    def test_receiver_cancel_while_all_paused_stops_batch(self):
        """全部暂停时子线程不读串口，调度器仍要发现接收端取消并复位。"""
        source = self.dir / "paused_remote_cancel.bin"
        source.write_bytes(os.urandom(300_000))
        key = file_key(str(source))
        pipe = MemoryPipe()
        sender = DpuartBatchSender(
            SlowingStream(pipe.b), paths=[str(source)],
            packet_size=1024, start_timeout=5, ack_timeout=2,
        )
        receiver = DpuartBatchReceiver(
            pipe.a, str(self.out), start_timeout=5, idle_grace=0.2,
        )
        errors = {}
        threads = []

        def runner(name, session):
            try:
                session.run()
            except BaseException as exc:  # noqa: BLE001
                errors[name] = exc

        for name, session in (("rx", receiver), ("tx", sender)):
            thread = threading.Thread(
                target=runner, args=(name, session), daemon=True
            )
            thread.start()
            threads.append(thread)
        try:
            _wait(
                lambda: sender.job_states().get(key, {}).get("transferred", 0) > 0,
                message="暂停取消测试文件没有开始发送",
            )
            self.assertTrue(sender.request_pause())
            _wait(
                lambda: sender.disconnect_safe and receiver.disconnect_safe,
                message="两端没有进入暂停状态",
            )
            receiver.request_cancel()
            for thread in threads:
                thread.join(5)
            self.assertFalse(threads[0].is_alive())
            self.assertFalse(threads[1].is_alive())
            self.assertIsInstance(errors.get("tx"), TransferCancelled)
            self.assertTrue(sender.remote_cancelled)
            self.assertEqual(
                sender.job_states().get(key, {}).get("state"), "cancelled"
            )
        finally:
            sender.request_cancel()
            receiver.request_cancel()
            for thread in threads:
                if thread.is_alive():
                    thread.join(2.0)
            pipe.close()

    def test_alias_names_initial_and_appended_files(self):
        """初始文件和传输中追加的文件都应使用别名作为接收端文件名。"""
        dir_a = self.dir / "a"
        dir_b = self.dir / "b"
        dir_a.mkdir()
        dir_b.mkdir()
        first = dir_a / "same.bin"
        second = dir_b / "same.bin"
        first.write_bytes(os.urandom(250_000))
        second.write_bytes(os.urandom(40_000))
        pipe = MemoryPipe()
        sender = DpuartBatchSender(
            SlowingStream(pipe.b), paths=[str(first)],
            packet_size=1024, start_timeout=5, ack_timeout=2,
            names={str(first): "初始别名.bin"},
        )
        receiver = DpuartBatchReceiver(
            pipe.a, str(self.out), start_timeout=5, idle_grace=0.3,
        )
        results = {}
        errors = {}
        threads = []

        def runner(name, session):
            try:
                results[name] = session.run()
            except BaseException as exc:  # noqa: BLE001
                errors[name] = exc

        for name, session in (("rx", receiver), ("tx", sender)):
            thread = threading.Thread(
                target=runner, args=(name, session), daemon=True
            )
            thread.start()
            threads.append(thread)
        try:
            _wait(
                lambda: sender.job_states().get(file_key(str(first)), {})
                .get("transferred", 0) > 0,
                message="初始别名文件没有开始发送",
            )
            self.assertEqual(
                sender.enqueue_files(
                    [str(second)], names={str(second): "追加别名.bin"}
                ),
                1,
            )
            # 文件还没开始时修改别名，接收端应使用最新名字
            sender.update_names({
                str(first): "初始别名.bin",
                str(second): "改名后别名.bin",
            })
            for thread in threads:
                thread.join(15)
            self.assertFalse(errors, errors)
            self.assertTrue((self.out / "初始别名.bin").exists())
            self.assertTrue((self.out / "改名后别名.bin").exists())
            self.assertFalse((self.out / "追加别名.bin").exists())
            self.assertFalse((self.out / "same.bin").exists())
            self.assertEqual(
                (self.out / "初始别名.bin").read_bytes(), first.read_bytes()
            )
            self.assertEqual(
                (self.out / "改名后别名.bin").read_bytes(), second.read_bytes()
            )
            self.assertEqual(len(results["rx"].files), 2)
        finally:
            if any(thread.is_alive() for thread in threads):
                sender.request_cancel()
                receiver.request_cancel()
                for thread in threads:
                    thread.join(2.0)
            pipe.close()

    def test_old_receiver_does_not_get_new_session_while_paused(self):
        """对端是旧单会话接收端时，暂停期间新文件保持排队而不是误发。"""
        first = self.dir / "legacy_a.bin"
        second = self.dir / "legacy_b.bin"
        first.write_bytes(os.urandom(300_000))
        second.write_bytes(os.urandom(20_000))
        key_a = file_key(str(first))
        key_b = file_key(str(second))
        pipe = MemoryPipe()
        sender = DpuartBatchSender(
            SlowingStream(pipe.b), paths=[str(first), str(second)],
            packet_size=1024, start_timeout=5, ack_timeout=2,
        )
        receiver = DpuartReceiver(pipe.a, str(self.out), start_timeout=5)
        errors = {}
        threads = []

        def runner(name, session):
            try:
                session.run()
            except BaseException as exc:  # noqa: BLE001 - 取消时线程正常退出
                errors[name] = exc

        for name, session in (("rx", receiver), ("tx", sender)):
            thread = threading.Thread(
                target=runner, args=(name, session), daemon=True
            )
            thread.start()
            threads.append(thread)
        try:
            _wait(
                lambda: sender.job_states().get(key_a, {})
                .get("transferred", 0) > 0,
                message="旧接收端测试文件没有开始发送",
            )
            self.assertTrue(sender.pause_file(str(first)))
            _wait(
                lambda: sender.job_states().get(key_a, {}).get("state") == "paused",
                message="旧接收端下 A 没有进入暂停",
            )
            time.sleep(0.5)
            self.assertEqual(
                sender.job_states().get(key_b, {}).get("state"), "queued"
            )
        finally:
            sender.request_cancel()
            receiver.request_cancel()
            for thread in threads:
                thread.join(2.0)
            pipe.close()
        # 取消后线程以取消异常结束属正常情况，不在这里断言 errors。

    def test_receiver_handles_old_batch_sender(self):
        """新接收端仍兼容旧发送端在同一个会话里连续发送多个文件。"""
        files = []
        for index, size in enumerate((0, 1, 17_000, 5_000)):
            path = self.dir / f"old_batch_{index}.bin"
            path.write_bytes(os.urandom(size))
            files.append(path)
        rx, tx = run_pair(
            lambda stream: DpuartBatchReceiver(
                stream, str(self.out), start_timeout=5, idle_grace=0.2
            ),
            lambda stream: DpuartSender(
                stream, paths=[str(path) for path in files],
                packet_size=1024, start_timeout=5, ack_timeout=2,
                session_id=0xA0B0,
            ),
            timeout=60,
        )
        self.assertEqual(len(rx.files), len(files))
        for path in files:
            self.assertEqual(sha256(self.out / path.name), sha256(path))
            self.assertTrue((self.out / path.name).exists())
        self.assertGreaterEqual(tx.bytes_transferred, 0)

    def test_global_pause_marks_disconnect_safe(self):
        """进度窗口的暂停仍保留“全部暂停后断开串口”的语义。"""
        source = self.dir / "global_pause.bin"
        source.write_bytes(os.urandom(200_000))
        pipe = MemoryPipe()
        sender = DpuartBatchSender(
            SlowingStream(pipe.b), paths=[str(source)],
            packet_size=1024, start_timeout=5, ack_timeout=2,
        )
        receiver = DpuartBatchReceiver(
            pipe.a, str(self.out), start_timeout=5, idle_grace=0.2,
        )
        results = {}
        errors = {}
        threads = []

        def runner(name, session):
            try:
                results[name] = session.run()
            except BaseException as exc:  # noqa: BLE001
                errors[name] = exc

        for name, session in (("rx", receiver), ("tx", sender)):
            thread = threading.Thread(
                target=runner, args=(name, session), daemon=True
            )
            thread.start()
            threads.append(thread)

        try:
            _wait(
                lambda: sender.job_states().get(file_key(str(source)), {})
                .get("transferred", 0) > 0,
                message="文件没有开始发送",
            )
            self.assertTrue(sender.request_pause())
            _wait(
                lambda: sender.disconnect_safe and receiver.disconnect_safe,
                message="两端没有进入可安全断开状态",
            )
            sender.request_resume()
            for thread in threads:
                thread.join(10)
            self.assertFalse(errors, errors)
            self.assertEqual(
                (self.out / source.name).read_bytes(), source.read_bytes()
            )
            self.assertFalse(sender.disconnect_safe)
        finally:
            if any(thread.is_alive() for thread in threads):
                sender.request_cancel()
                receiver.request_cancel()
                for thread in threads:
                    thread.join(2.0)
            pipe.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
