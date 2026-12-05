"""基于 pyserial 的串口传输层。

读取线程持续把串口数据放入接收缓冲区；终端模式由 UI 轮询取走，
传输模式由协议层阻塞读取。这样协议层可以安全地在工作线程里运行。
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Optional

import serial
from serial.tools import list_ports

from .common import ByteStream

MIN_BAUDRATE = 300
MAX_BAUDRATE = 15_000_000
STANDARD_BAUDRATES = (
    9600,
    19200,
    38400,
    57600,
    115200,
    230400,
    460800,
    921600,
    1_500_000,
    2_000_000,
    3_000_000,
    4_000_000,
    6_000_000,
    8_000_000,
    9_000_000,
    12_000_000,
    15_000_000,
)


def validate_baudrate(value: int) -> int:
    """校验并返回波特率，最大 15 Mbps。"""
    baudrate = int(value)
    if not MIN_BAUDRATE <= baudrate <= MAX_BAUDRATE:
        raise ValueError(
            f"波特率必须在 {MIN_BAUDRATE} 到 {MAX_BAUDRATE} 之间（当前 {baudrate}）。"
        )
    return baudrate


@dataclass
class SerialConfig:
    port: str = ""
    baudrate: int = 115200
    bytesize: int = 8
    parity: str = "N"  # N/E/O/M/S
    stopbits: float = 1
    flow: str = "none"  # none / rtscts / xonxoff
    dtr: Optional[bool] = True
    rts: Optional[bool] = True

    @property
    def summary(self) -> str:
        return f"{self.port}  {self.baudrate} {self.bytesize}{self.parity}{int(self.stopbits)}"


def available_ports() -> list[tuple[str, str]]:
    """返回 [(设备名, 描述), ...]，例如 ("COM3", "USB-SERIAL CH340 (COM3)")。"""
    result: list[tuple[str, str]] = []
    for p in list_ports.comports():
        desc = p.description or p.device
        result.append((p.device, desc))
    result.sort(key=lambda item: _port_sort_key(item[0]))
    return result


def _port_sort_key(device: str) -> tuple[str, int]:
    prefix = "".join(ch for ch in device if not ch.isdigit())
    digits = "".join(ch for ch in device if ch.isdigit())
    return prefix, int(digits) if digits else 0


class SerialTransport(ByteStream):
    """线程安全的串口字节流。"""

    READ_CHUNK = 4096
    READ_TIMEOUT = 0.02

    def __init__(self) -> None:
        self._ser: Optional[serial.Serial] = None
        self._reader: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._cond = threading.Condition()
        self._rx = bytearray()
        self._write_lock = threading.Lock()
        self._session_active = False
        self._error: Optional[str] = None
        self.rx_bytes = 0
        self.tx_bytes = 0
        self.config: Optional[SerialConfig] = None

    # -- 生命周期 ---------------------------------------------------------
    def open(self, config: SerialConfig) -> None:
        baudrate = validate_baudrate(config.baudrate)
        self.close()
        self._stop.clear()
        self._error = None
        parity = {
            "N": serial.PARITY_NONE,
            "E": serial.PARITY_EVEN,
            "O": serial.PARITY_ODD,
            "M": serial.PARITY_MARK,
            "S": serial.PARITY_SPACE,
        }.get(config.parity.upper(), serial.PARITY_NONE)
        stopbits = (
            serial.STOPBITS_ONE
            if float(config.stopbits) == 1
            else serial.STOPBITS_ONE_POINT_FIVE
            if float(config.stopbits) == 1.5
            else serial.STOPBITS_TWO
        )
        self._ser = serial.Serial(
            port=config.port,
            baudrate=baudrate,
            bytesize=int(config.bytesize),
            parity=parity,
            stopbits=stopbits,
            timeout=self.READ_TIMEOUT,
            write_timeout=5.0,
            xonxoff=(config.flow == "xonxoff"),
            rtscts=(config.flow == "rtscts"),
            dsrdtr=False,
        )
        try:
            if config.dtr is not None:
                self._ser.dtr = bool(config.dtr)
            if config.rts is not None:
                self._ser.rts = bool(config.rts)
        except Exception:
            try:
                self._ser.close()
            except Exception:
                pass
            self._ser = None
            raise
        self.config = config
        with self._cond:
            self._rx.clear()
            self._session_active = False
        self.rx_bytes = 0
        self.tx_bytes = 0
        self._reader = threading.Thread(
            target=self._read_loop, name="serial-reader", daemon=True
        )
        self._reader.start()

    def close(self) -> None:
        self._stop.set()
        ser = self._ser
        self._ser = None
        if ser is not None:
            try:
                ser.close()
            except Exception:
                pass
        with self._cond:
            self._session_active = False
            self._cond.notify_all()
        reader = self._reader
        if reader is not None and reader.is_alive() and reader is not threading.current_thread():
            reader.join(timeout=1.0)
        self._reader = None
        self.config = None

    @property
    def is_open(self) -> bool:
        return self._ser is not None and self._ser.is_open

    @property
    def error(self) -> Optional[str]:
        return self._error

    def _read_loop(self) -> None:
        ser = self._ser
        if ser is None:
            return
        while not self._stop.is_set():
            try:
                # 不要直接 read(4096)：Windows 上会等满 4096 字节或 20ms 才返回，
                # 导致每个 ZMODEM/Kermit 小包都平白多出约 20ms 延迟。
                # 先看驱动里已有多少字节，有多少读多少，没有数据时再阻塞读 1 字节。
                waiting = ser.in_waiting
                data = ser.read(min(self.READ_CHUNK, waiting) if waiting > 0 else 1)
            except Exception as exc:  # 拔掉 USB 串口时会走到这里
                if not self._stop.is_set():
                    self._error = f"串口读取失败：{exc}"
                break
            if data:
                with self._cond:
                    self._rx.extend(data)
                    self.rx_bytes += len(data)
                    self._cond.notify_all()
        if not self._stop.is_set():
            with self._cond:
                self._cond.notify_all()

    # -- ByteStream -------------------------------------------------------
    def write(self, data: bytes) -> None:
        if not data:
            return
        ser = self._ser
        if ser is None or not ser.is_open:
            raise OSError("串口未打开")
        with self._write_lock:
            try:
                ser.write(data)
            except Exception as exc:
                raise OSError(f"串口写入失败：{exc}") from exc
        self.tx_bytes += len(data)

    def read(self, max_bytes: int, timeout: float) -> bytes:
        if max_bytes <= 0:
            return b""
        deadline = time.monotonic() + max(0.0, timeout)
        with self._cond:
            while not self._rx:
                if self._ser is None or self._stop.is_set():
                    return b""
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return b""
                self._cond.wait(min(remaining, 0.1))
            n = min(max_bytes, len(self._rx))
            data = bytes(self._rx[:n])
            del self._rx[:n]
            return data

    def flush_input(self) -> None:
        with self._cond:
            self._rx.clear()

    # -- 终端 / 传输切换 --------------------------------------------------
    @property
    def session_active(self) -> bool:
        return self._session_active

    def begin_session(self, prebuffer: bytes = b"") -> None:
        """进入传输模式；prebuffer 会放回接收队列最前面。"""
        with self._cond:
            if prebuffer:
                self._rx = bytearray(prebuffer) + self._rx
            self._session_active = True
            self._cond.notify_all()

    def end_session(self) -> None:
        with self._cond:
            self._session_active = False
            self._cond.notify_all()

    def take_rx(self) -> bytes:
        """取走终端显示所需的全部接收数据（仅在非传输模式调用）。"""
        with self._cond:
            data = bytes(self._rx)
            self._rx.clear()
            return data

    def wait_rx(self, timeout: float = 0.05) -> None:
        with self._cond:
            if not self._rx:
                self._cond.wait(timeout)
