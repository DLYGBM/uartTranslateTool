import os
import socket
import struct
import sys
import time
import unittest
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))
sys.path.insert(0, str(BASE / "libs"))

from serialtransfer.core.protocols.tftp import TFTPServer, OP_DATA, OP_ACK, OP_RRQ, OP_WRQ, OP_ERROR
from tests.tmpdir import make_temp_dir, remove_temp_dir


def tftp_download(port, filename):
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.settimeout(3)
    sock.sendto(struct.pack("!H", OP_RRQ) + filename.encode() + b"\0octet\0", ("127.0.0.1", port))
    out = bytearray()
    expected = 1
    server = None
    while True:
        data, server = sock.recvfrom(65536)
        opcode = struct.unpack("!H", data[:2])[0]
        if opcode == OP_ERROR:
            raise RuntimeError(data[4:].decode(errors="replace"))
        block = struct.unpack("!H", data[2:4])[0]
        if block != expected:
            raise RuntimeError(f"bad block {block}")
        out += data[4:]
        sock.sendto(struct.pack("!HH", OP_ACK, block), server)
        if len(data) - 4 < 512:
            break
        expected += 1
    sock.close()
    return bytes(out)


def tftp_upload(port, filename, payload):
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.settimeout(3)
    sock.sendto(struct.pack("!H", OP_WRQ) + filename.encode() + b"\0octet\0", ("127.0.0.1", port))
    data, server = sock.recvfrom(65536)  # ACK 0, 获取 TID
    block = 1
    offset = 0
    while True:
        chunk = payload[offset:offset + 512]
        packet = struct.pack("!HH", OP_DATA, block) + chunk
        sock.sendto(packet, server)
        data, _ = sock.recvfrom(65536)
        op = struct.unpack("!H", data[:2])[0]
        if op == OP_ERROR:
            raise RuntimeError(data[4:].decode(errors="replace"))
        ack = struct.unpack("!H", data[2:4])[0]
        assert ack == block, (ack, block)
        offset += len(chunk)
        if len(chunk) < 512:
            break
        block += 1
    sock.close()


class TestTFTP(unittest.TestCase):
    def setUp(self):
        self.dir = make_temp_dir()
        self.server = TFTPServer(str(self.dir), port=0)
        self.server.start()
        # port=0 时由系统分配，读取实际端口
        self.port = self.server._sock.getsockname()[1]

    def tearDown(self):
        self.server.stop()
        remove_temp_dir(self.dir)

    def test_download(self):
        payload = os.urandom(5000)
        (self.dir / "fw.bin").write_bytes(payload)
        self.assertEqual(tftp_download(self.port, "fw.bin"), payload)

    def test_upload(self):
        payload = os.urandom(1500)
        tftp_upload(self.port, "up.bin", payload)
        target = self.dir / "up.bin"
        for _ in range(50):
            if target.exists():
                break
            time.sleep(0.05)
        self.assertEqual(target.read_bytes(), payload)

    def test_traversal_rejected(self):
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.settimeout(3)
        sock.sendto(struct.pack("!H", OP_RRQ) + b"../secret\0octet\0", ("127.0.0.1", self.port))
        data, _ = sock.recvfrom(65536)
        op = struct.unpack("!H", data[:2])[0]
        self.assertEqual(op, OP_ERROR)
        sock.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
