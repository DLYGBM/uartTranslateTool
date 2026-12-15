"""硬件自检：在两只串口（例如 CH340）之间跑一次真实文件传输。

用法（发送端和接收端可以是同一台电脑上的两个 USB-CH340）::

    python tools\\serial_check.py --tx COM5 --rx COM6 --baud 115200 --size 64

脚本会生成随机数据，通过 ZMODEM 从 TX 串口发到 RX 串口并校验 SHA-256。
注意：必须用杜邦线交叉连接 TX↔RX、GND↔GND；两端不要同时接 VCC。
"""

from __future__ import annotations

import argparse
import hashlib
import os
import shutil
import sys
import threading
import time
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))
if (BASE / "libs").is_dir() and sys.version_info[:2] == (3, 14):
    sys.path.insert(0, str(BASE / "libs"))

from serialtransfer.core.protocols.dpuart import DpuartReceiver, DpuartSender
from serialtransfer.core.protocols.kermit import KermitReceiver, KermitSender
from serialtransfer.core.protocols.xmodem import XmodemReceiver, XmodemSender
from serialtransfer.core.protocols.ymodem import YmodemReceiver, YmodemSender
from serialtransfer.core.protocols.zmodem import ZmodemReceiver, ZmodemSender
from serialtransfer.core.serial_transport import SerialConfig, SerialTransport


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(131072), b""):
            h.update(chunk)
    return h.hexdigest()


def main() -> int:
    parser = argparse.ArgumentParser(description="两只串口之间的传输自检")
    parser.add_argument("--tx", required=True, help="发送端串口，例如 COM5")
    parser.add_argument("--rx", required=True, help="接收端串口，例如 COM6")
    parser.add_argument("--baud", type=int, default=115200, help="波特率，最高 15000000")
    parser.add_argument("--size", type=int, default=64, help="测试文件大小（KB）")
    parser.add_argument("--protocol",
                        choices=("zmodem", "dpuart", "ymodem", "xmodem", "kermit"),
                        default="zmodem")
    parser.add_argument("--frame", type=int, default=4096, help="ZMODEM 帧大小，默认 4096")
    parser.add_argument("--packet", type=int, default=4096,
                        help="DPUART 包大小（128～16384），默认 4096")
    parser.add_argument("--pattern", choices=("random", "zeros", "ff"), default="random",
                        help="测试数据：random（默认）/ zeros / ff")
    parser.add_argument("--keep", action="store_true", help="保留测试文件")
    args = parser.parse_args()

    work = BASE / ".serial_check"
    if work.exists():
        shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True, exist_ok=True)
    out = work / "received"
    out.mkdir()
    source = work / "payload.bin"
    size_bytes = max(1, args.size) * 1024
    if args.pattern == "zeros":
        data = b"\0" * size_bytes
    elif args.pattern == "ff":
        data = b"\xff" * size_bytes
    else:
        data = os.urandom(size_bytes)
    source.write_bytes(data)

    tx_transport = SerialTransport()
    rx_transport = SerialTransport()
    try:
        tx_transport.open(SerialConfig(port=args.tx, baudrate=args.baud))
        rx_transport.open(SerialConfig(port=args.rx, baudrate=args.baud))
    except Exception as exc:  # noqa: BLE001
        print(f"打开串口失败：{exc}")
        return 2
    time.sleep(0.2)
    tx_transport.flush_input()
    rx_transport.flush_input()

    if args.protocol == "zmodem":
        receiver = ZmodemReceiver(rx_transport, str(out), start_timeout=30)
        sender = ZmodemSender(tx_transport, [str(source)], handshake_timeout=30,
                              frame_size=args.frame)
        expected = out / source.name
    elif args.protocol == "dpuart":
        receiver = DpuartReceiver(rx_transport, str(out), start_timeout=30)
        timeout = max(5.0, args.packet * 10.0 / max(1, args.baud) * 3.0 + 2.0)
        sender = DpuartSender(tx_transport, str(source), packet_size=args.packet,
                              start_timeout=30, ack_timeout=timeout)
        expected = out / source.name
    elif args.protocol == "ymodem":
        receiver = YmodemReceiver(rx_transport, str(out), start_timeout=30)
        sender = YmodemSender(tx_transport, [str(source)])
        expected = out / source.name
    elif args.protocol == "kermit":
        receiver = KermitReceiver(rx_transport, str(out), start_timeout=30)
        sender = KermitSender(tx_transport, [str(source)])
        expected = out / source.name
    else:
        receiver = XmodemReceiver(rx_transport, str(out), "payload.bin", start_timeout=30)
        sender = XmodemSender(tx_transport, str(source), start_timeout=30)
        expected = out / "payload.bin"

    result = {}
    errors = []

    def run(name, session):
        started = time.monotonic()
        try:
            session.run()
            result[name] = time.monotonic() - started
        except BaseException as exc:  # noqa: BLE001
            errors.append(f"{name}: {exc!r}")

    print(f"开始传输：{args.protocol.upper()}  {len(data)/1024:.1f} KB  "
          f"{args.tx} -> {args.rx}  {args.baud} bps")
    rx_thread = threading.Thread(target=run, args=("RX", receiver), daemon=True)
    tx_thread = threading.Thread(target=run, args=("TX", sender), daemon=True)
    rx_thread.start()
    tx_thread.start()
    rx_thread.join(120)
    tx_thread.join(120)
    tx_transport.close()
    rx_transport.close()

    if errors:
        print("传输失败：")
        for error in errors:
            print("  " + error)
        return 1
    if not expected.exists():
        print(f"未找到接收文件：{expected}")
        return 1

    if args.protocol == "xmodem":
        received = expected.read_bytes()[: len(data)]
        ok = received == data
    else:
        ok = sha256(expected) == sha256(source)
    elapsed = max(result.values()) if result else 0.0
    speed = len(data) / elapsed / 1024 if elapsed else 0.0
    print(f"完成：{elapsed:.2f} 秒，约 {speed:.1f} KB/s")
    print("SHA-256 校验：" + ("通过" if ok else "失败"))
    if not args.keep:
        shutil.rmtree(work, ignore_errors=True)
    else:
        print(f"测试文件保留在：{work}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
