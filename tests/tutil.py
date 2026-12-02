"""协议回环测试工具。"""

from __future__ import annotations

import hashlib
import threading
import time
from pathlib import Path


def run_pair(receiver_factory, sender_factory, timeout: float = 30.0):
    """在内存管道两端同时运行接收/发送会话，返回 (接收结果, 发送结果)。"""
    from serialtransfer.core.pipe import MemoryPipe

    pipe = MemoryPipe()
    receiver = receiver_factory(pipe.a)
    sender = sender_factory(pipe.b)
    results = {}
    errors = {}
    done = threading.Event()

    def runner(name, session):
        try:
            results[name] = session.run()
        except BaseException as exc:  # noqa: BLE001
            errors[name] = exc
        finally:
            if len(results) + len(errors) >= 2:
                done.set()

    t1 = threading.Thread(target=runner, args=("rx", receiver), daemon=True)
    t2 = threading.Thread(target=runner, args=("tx", sender), daemon=True)
    t1.start()
    t2.start()
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if done.is_set():
            break
        time.sleep(0.02)
    if not done.is_set():
        receiver.request_cancel()
        sender.request_cancel()
        t1.join(1.0)
        t2.join(1.0)
        pipe.close()
        raise TimeoutError("传输线程未结束")
    pipe.close()
    if errors:
        name, exc = next(iter(errors.items()))
        raise AssertionError(f"{name} 失败: {exc!r}") from exc
    return results["rx"], results["tx"]


def sha256(path: str | Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(131072), b""):
            h.update(chunk)
    return h.hexdigest()
