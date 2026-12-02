"""极简 TFTP 服务器（RFC 1350，octet 模式，512 字节块）。

SecureCRT 的 “Start TFTP Server” 用于给路由器/交换机等设备上传或下载
文件；这里实现同样的功能。仅监听 UDP，不依赖串口。
"""

from __future__ import annotations

import os
import socket
import struct
import threading
from typing import Callable, Optional

OP_RRQ = 1
OP_WRQ = 2
OP_DATA = 3
OP_ACK = 4
OP_ERROR = 5

BLOCK_SIZE = 512
TIMEOUT = 3.0
RETRIES = 5

LogCallback = Callable[[str], None]


class TFTPServer:
    def __init__(
        self,
        root: str,
        host: str = "0.0.0.0",
        port: int = 69,
        allow_write: bool = True,
        log: Optional[LogCallback] = None,
    ) -> None:
        self.root = os.path.realpath(root)
        self.host = host
        self.port = int(port)
        self.allow_write = allow_write
        self.log = log or (lambda _msg: None)
        self._sock: Optional[socket.socket] = None
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._workers: list[threading.Thread] = []
        self._lock = threading.Lock()

    @property
    def is_running(self) -> bool:
        return self._sock is not None

    def start(self) -> None:
        if self.is_running:
            return
        os.makedirs(self.root, exist_ok=True)
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.settimeout(0.5)
        try:
            sock.bind((self.host, self.port))
        except OSError:
            sock.close()
            raise
        self._sock = sock
        self.port = sock.getsockname()[1]
        self._stop.clear()
        self._thread = threading.Thread(target=self._accept_loop, name="tftp-accept", daemon=True)
        self._thread.start()
        self.log(f"TFTP 服务器已启动：{self.host}:{self.port}，根目录 {self.root}")

    def stop(self) -> None:
        self._stop.set()
        sock = self._sock
        self._sock = None
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None
        with self._lock:
            workers = list(self._workers)
        for worker in workers:
            worker.join(timeout=0.5)
        self.log("TFTP 服务器已停止")

    def _accept_loop(self) -> None:
        sock = self._sock
        if sock is None:
            return
        while not self._stop.is_set():
            try:
                data, addr = sock.recvfrom(4096)
            except socket.timeout:
                continue
            except OSError:
                break
            if len(data) < 4:
                continue
            opcode = struct.unpack("!H", data[:2])[0]
            if opcode not in (OP_RRQ, OP_WRQ):
                continue
            if opcode == OP_WRQ and not self.allow_write:
                self._send_error(sock, addr, 2, "写入被禁用")
                continue
            worker = threading.Thread(
                target=self._handle_request, args=(data, addr, opcode),
                name="tftp-transfer", daemon=True,
            )
            with self._lock:
                self._workers.append(worker)
            worker.start()

    def _handle_request(self, request: bytes, addr, opcode: int) -> None:
        try:
            parts = request[2:].split(b"\0")
            if len(parts) < 2:
                return
            filename = parts[0].decode("utf-8", errors="replace")
            mode = parts[1].decode("ascii", errors="ignore").lower()
            if mode not in ("octet", "netascii"):
                self._send_error(self._sock, addr, 4, "仅支持 octet 模式")
                return
            path = self._resolve(filename)
            if path is None:
                self._send_error(self._sock, addr, 2, "非法文件名")
                return
            if opcode == OP_RRQ:
                self._serve_read(path, filename, addr)
            else:
                self._serve_write(path, filename, addr)
        finally:
            with self._lock:
                self._workers = [t for t in self._workers if t is not threading.current_thread()]

    def _resolve(self, filename: str) -> Optional[str]:
        name = filename.replace("\\", "/").lstrip("/")
        candidate = os.path.realpath(os.path.join(self.root, name))
        if candidate != self.root and not candidate.startswith(self.root + os.sep):
            return None
        if not os.path.basename(candidate):
            return None
        return candidate

    def _serve_read(self, path: str, shown_name: str, addr) -> None:
        if not os.path.isfile(path):
            self._send_error(self._sock, addr, 1, "文件不存在")
            return
        sock = self._new_transfer_socket()
        try:
            self.log(f"TFTP 下载：{shown_name} → {addr[0]}:{addr[1]}")
            with open(path, "rb") as fh:
                block = 1
                while not self._stop.is_set():
                    data = fh.read(BLOCK_SIZE)
                    packet = struct.pack("!HH", OP_DATA, block) + data
                    if not self._send_data(sock, addr, packet, block):
                        self.log(f"TFTP 下载超时：{shown_name}")
                        return
                    if len(data) < BLOCK_SIZE:
                        break
                    block = (block + 1) & 0xFFFF
            self.log(f"TFTP 下载完成：{shown_name}")
        except OSError as exc:
            self._send_error(sock, addr, 0, str(exc))
            self.log(f"TFTP 下载失败：{shown_name}: {exc}")
        finally:
            sock.close()

    def _serve_write(self, path: str, shown_name: str, addr) -> None:
        parent = os.path.dirname(path)
        os.makedirs(parent, exist_ok=True)
        tmp = path + ".part"
        sock = self._new_transfer_socket()
        self.log(f"TFTP 上传：{addr[0]}:{addr[1]} → {shown_name}")
        try:
            sock.sendto(struct.pack("!HH", OP_ACK, 0), addr)
            with open(tmp, "wb") as fh:
                expected = 1
                while not self._stop.is_set():
                    packet = self._recv_timeout(sock)
                    if packet is None:
                        self.log(f"TFTP 上传超时：{shown_name}")
                        return
                    opcode, payload = packet[0], packet[1]
                    if opcode == OP_ERROR:
                        return
                    if opcode != OP_DATA or len(payload) < 4:
                        continue
                    block = struct.unpack("!H", payload[2:4])[0]
                    if block == expected:
                        fh.write(payload[4:])
                        sock.sendto(struct.pack("!HH", OP_ACK, block), addr)
                        if len(payload[4:]) < BLOCK_SIZE:
                            break
                        expected = (expected + 1) & 0xFFFF
                    elif block == ((expected - 1) & 0xFFFF):
                        sock.sendto(struct.pack("!HH", OP_ACK, block), addr)
            os.replace(tmp, path)
            self.log(f"TFTP 上传完成：{shown_name}")
        except OSError as exc:
            try:
                os.remove(tmp)
            except OSError:
                pass
            self._send_error(sock, addr, 0, str(exc))
            self.log(f"TFTP 上传失败：{shown_name}: {exc}")
        finally:
            sock.close()

    def _send_data(self, sock: socket.socket, addr, packet: bytes, block: int) -> bool:
        for _ in range(RETRIES):
            if self._stop.is_set():
                return False
            sock.sendto(packet, addr)
            result = self._recv_timeout(sock)
            if result is None:
                continue
            opcode, payload = result
            if opcode == OP_ACK and len(payload) >= 4:
                ack_block = struct.unpack("!H", payload[2:4])[0]
                if ack_block == block:
                    return True
            if opcode == OP_ERROR:
                return False
        return False

    def _recv_timeout(self, sock: socket.socket):
        try:
            data, _addr = sock.recvfrom(65536)
        except socket.timeout:
            return None
        except OSError:
            return None
        if len(data) < 2:
            return None
        return struct.unpack("!H", data[:2])[0], data

    def _new_transfer_socket(self) -> socket.socket:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.bind(("", 0))
        sock.settimeout(TIMEOUT)
        return sock

    @staticmethod
    def _send_error(sock: Optional[socket.socket], addr, code: int, message: str) -> None:
        if sock is None:
            return
        payload = struct.pack("!HH", OP_ERROR, code) + message.encode("utf-8", errors="replace") + b"\0"
        try:
            sock.sendto(payload, addr)
        except OSError:
            pass
