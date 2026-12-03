"""Minimal Solarman V5 data logger simulator for tests (holding registers only)."""

import socket
import struct
import threading


def crc16(data: bytes) -> int:
    crc = 0xFFFF
    for b in data:
        crc ^= b
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
    return crc


class FakeLogger:
    def __init__(self, serial: int, regs: dict[int, int]):
        self.serial = serial
        self.regs = dict(regs)
        self.writes = []
        self.sock = socket.socket()
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(4)
        self.port = self.sock.getsockname()[1]
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self._client, args=(conn,), daemon=True).start()

    def _client(self, conn):
        buf = b""
        while True:
            data = conn.recv(4096)
            if not data:
                return
            buf += data
            while len(buf) >= 13:
                length = struct.unpack("<H", buf[1:3])[0]
                total = 13 + length
                if len(buf) < total:
                    break
                frame, buf = buf[:total], buf[total:]
                conn.sendall(self._handle(frame))

    def _handle(self, frame: bytes) -> bytes:
        seq = frame[5:7]
        rtu = frame[11 + 15:-2]
        slave, func = rtu[0], rtu[1]
        if func == 3:
            addr, qty = struct.unpack(">HH", rtu[2:6])
            vals = [self.regs.get(addr + i, 0) for i in range(qty)]
            body = bytes([slave, 3, qty * 2]) + b"".join(struct.pack(">H", v) for v in vals)
        elif func == 16:
            addr, qty = struct.unpack(">HH", rtu[2:6])
            vals = struct.unpack(">" + "H" * qty, rtu[7:7 + 2 * qty])
            for i, v in enumerate(vals):
                self.regs[addr + i] = v
                self.writes.append((addr + i, v))
            body = bytes([slave, 16]) + struct.pack(">HH", addr, qty)
        else:
            body = bytes([slave, func | 0x80, 1])
        body += struct.pack("<H", crc16(body))
        payload = bytes([0x02, 0x01]) + b"\x00" * 12 + body
        header = b"\xa5" + struct.pack("<H", len(payload)) + struct.pack("<H", 0x1510) + seq + struct.pack("<I", self.serial)
        msg = header + payload
        return msg + bytes([sum(msg[1:]) & 0xFF, 0x15])

    def close(self):
        self.sock.close()
