"""Test doubles. No adapter, no vehicle, no serial port is ever opened.

FakeVehicle   OBD-II modules that follow ISO 15765 and SAE J1979 strictly.
FakeSerial    a text ELM327 with spaces off and headers on, as this tool sets it.
KernelBus     a python-can-like bus with a stock E92 that accepts the read
              kernel and then answers as SCPB-R2e. Runs on a fake clock.
"""

from __future__ import annotations

import time as _real_time
from collections import deque

from scantool_public.transport.adapter import CanFrame

FUNCTIONAL = 0x7DF


# --------------------------------------------------------------------------
# OBD-II on a Transport
# --------------------------------------------------------------------------
class FakeModule:
    """One OBD-II module. replies maps request bytes to reply payload bytes."""

    def __init__(self, txid: int, replies: dict[bytes, bytes]):
        self.txid = txid
        self.rxid = txid + 8
        self.replies = dict(replies)
        self._waiting: list[bytes] = []  # consecutive frames held until flow control

    def on_frame(self, dest: int, data: bytes) -> list[CanFrame]:
        out: list[CanFrame] = []
        kind = data[0] >> 4
        if kind == 3:
            # Flow control is only valid on this module's own request ID.
            if dest == self.txid and self._waiting:
                out = [CanFrame(self.rxid, f, _real_time.time()) for f in self._waiting]
                self._waiting = []
            return out
        if kind != 0 or dest not in (self.txid, FUNCTIONAL):
            return out
        n = data[0] & 0x0F
        req = bytes(data[1 : 1 + n])
        payload = self.replies.get(req)
        if payload is None:
            return out
        self._waiting = []
        if len(payload) <= 7:
            frame = (bytes([len(payload)]) + payload).ljust(8, b"\x00")
            return [CanFrame(self.rxid, frame, _real_time.time())]
        first = bytes([0x10 | (len(payload) >> 8), len(payload) & 0xFF]) + payload[:6]
        rest = payload[6:]
        sn = 1
        while rest:
            self._waiting.append((bytes([0x20 | (sn & 0x0F)]) + rest[:7]).ljust(8, b"\x00"))
            rest = rest[7:]
            sn += 1
        return [CanFrame(self.rxid, first, _real_time.time())]


class FakeVehicle:
    """Transport with one or more FakeModules. busy=True adds broadcast traffic."""

    name = "fake"

    def __init__(self, modules: list[FakeModule], *, busy: bool = False):
        self.modules = modules
        self.busy = busy
        self.q: deque[CanFrame] = deque()
        self.sent: list[tuple[int, bytes]] = []

    def open(self) -> None:
        return

    def close(self) -> None:
        return

    def send(self, arbitration_id: int, data: bytes) -> None:
        data = bytes(data)
        self.sent.append((int(arbitration_id), data))
        for mod in self.modules:
            self.q.extend(mod.on_frame(int(arbitration_id), data))

    def recv(self, timeout: float):
        if self.q:
            return self.q.popleft()
        if self.busy:
            _real_time.sleep(0.001)
            return CanFrame(0x0C9, b"\x11" * 8, _real_time.time())
        if timeout > 0:
            _real_time.sleep(min(timeout, 0.005))
        return None


def dtc_reply(sid: int, codes: list[tuple[int, int]]) -> bytes:
    body = bytes([sid, len(codes)])
    for a, b in codes:
        body += bytes([a, b])
    return body


# --------------------------------------------------------------------------
# ELM327 text adapter
# --------------------------------------------------------------------------
class FakeSerial:
    """ELM327 on a serial port. Spaces off, headers on, own flow control."""

    def __init__(self, modules: list[FakeModule]):
        self.modules = modules
        self.header = FUNCTIONAL
        self.cra: int | None = None
        self.commands: list[str] = []
        self._out = bytearray()

    # pyserial surface used by Elm327Transport
    @property
    def in_waiting(self) -> int:
        return len(self._out)

    def read(self, n: int) -> bytes:
        chunk = bytes(self._out[:n])
        del self._out[:n]
        return chunk

    def reset_input_buffer(self) -> None:
        self._out.clear()

    def flush(self) -> None:
        return

    def close(self) -> None:
        return

    def write(self, raw: bytes) -> None:
        cmd = raw.decode("ascii").strip().upper()
        self.commands.append(cmd)
        self._out.clear()
        if cmd.startswith("AT"):
            if cmd.startswith("ATSH"):
                self.header = int(cmd[4:], 16)
            elif cmd.startswith("ATCRA"):
                self.cra = int(cmd[5:], 16) if len(cmd) > 5 else None
            elif cmd == "ATAR":
                self.cra = None
            self._out += b"OK\r\r>"
            return
        req = bytes.fromhex(cmd)
        frame = (bytes([len(req)]) + req).ljust(8, b"\x00")
        lines: list[str] = []
        heard: list[CanFrame] = []
        for mod in self.modules:
            first = mod.on_frame(self.header, frame)
            heard.extend(first)
        # The ELM sends flow control itself; consecutive frames interleave.
        tails = []
        for mod in self.modules:
            tails.append(mod.on_frame(mod.txid, b"\x30\x00\x00\x00\x00\x00\x00\x00"))
        while any(tails):
            for t in tails:
                if t:
                    heard.append(t.pop(0))
        for fr in heard:
            if self.cra is not None and fr.arbitration_id != self.cra:
                continue
            lines.append(f"{fr.arbitration_id:03X}{fr.data.hex().upper()}")
        text = "\r".join(lines) if lines else "NO DATA"
        self._out += (text + "\r\r>").encode("ascii")


# --------------------------------------------------------------------------
# E92 on a raw CAN bus, with the read kernel
# --------------------------------------------------------------------------
class FakeClock:
    """Stands in for the time module inside ecu_bin_extractor."""

    def __init__(self):
        self.now = 1_700_000_000.0

    def time(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += max(0.0, float(seconds))

    def strftime(self, fmt: str, *args) -> str:
        return _real_time.strftime(fmt, *args)


TEST_VIN = "TESTSCANTJ0L00001"  # made up; tenth character J reads as model year 2018
TEST_CALS = b"1269675312345678"
ECC_HOLES = ((0x1FFF8, 8), (0x2FFF8, 8))
SHADOW_BASE = 0x00FFC000


class KernelBus:
    """Stock E92 (late, 5-byte seed) then SCPB-R2e. Frames only, like metal."""

    def __init__(self, clock: FakeClock, flash: bytes, shadow: bytes = b""):
        self.clock = clock
        self.flash = bytes(flash)
        self.shadow = bytes(shadow)
        self.rx: deque = deque()
        self.kernel = False
        self.kernel_uploads = 0
        self.resets = 0
        self.ignore_resets = 0      # drop this many $11 requests
        self.dead_addrs: set[int] = set()   # $23 at these addresses is never answered
        self.wrong_addr_for: dict[int, int] = {}  # $23 X answered with the block at Y
        self.read_log: list[tuple[int, int]] = []
        self.slow_start_s = 0.0     # kernel stays silent this long after it starts
        self._alive_at = 0.0
        self._mf: bytearray | None = None
        self._mf_need = 0
        self.channel_info = "fake"

    # ---- python-can surface ----
    def send(self, msg, timeout=None) -> None:
        del timeout
        arb = int(msg.arbitration_id)
        data = bytes(msg.data).ljust(8, b"\x00")
        if arb == 0x7DF:
            if not self.kernel and data[1:3] == b"\x01\x42":
                self._emit(bytes([0x04, 0x41, 0x42, 0x2E, 0xE0, 0, 0, 0]))  # 12.0 V
            return
        if arb != 0x7E0:
            return
        kind = data[0] >> 4
        if kind == 0:
            n = data[0] & 0x0F
            self._request(bytes(data[1 : 1 + n]))
        elif kind == 1:
            self._mf_need = ((data[0] & 0x0F) << 8) | data[1]
            self._mf = bytearray(data[2:8])
            self._emit(b"\x30\x00\x00\x00\x00\x00\x00\x00")
        elif kind == 2 and self._mf is not None:
            self._mf.extend(data[1:8])
            if len(self._mf) >= self._mf_need:
                req = bytes(self._mf[: self._mf_need])
                self._mf = None
                self._request(req)

    def recv(self, timeout=None):
        if self.rx:
            return self.rx.popleft()
        self.clock.now += float(timeout or 0.0)
        return None

    def shutdown(self) -> None:
        return

    # ---- module behaviour ----
    def _emit(self, frame: bytes) -> None:
        import can

        self.rx.append(
            can.Message(
                arbitration_id=0x7E8,
                data=bytes(frame).ljust(8, b"\x00"),
                is_extended_id=False,
                timestamp=self.clock.now,
            )
        )

    def _reply(self, payload: bytes) -> None:
        if len(payload) <= 7:
            self._emit(bytes([len(payload)]) + payload)
            return
        self._emit(bytes([0x10 | (len(payload) >> 8), len(payload) & 0xFF]) + payload[:6])
        rest = payload[6:]
        sn = 1
        while rest:
            self._emit(bytes([0x20 | (sn & 0x0F)]) + rest[:7])
            rest = rest[7:]
            sn += 1

    def _mem(self, addr: int, n: int) -> bytes:
        out = bytearray()
        for a in range(addr, addr + n):
            if any(lo <= a < lo + ln for lo, ln in ECC_HOLES):
                out.append(0xFF)
            elif a >= SHADOW_BASE:
                off = a - SHADOW_BASE
                out.append(self.shadow[off] if off < len(self.shadow) else 0xFF)
            else:
                out.append(self.flash[a] if a < len(self.flash) else 0xFF)
        return bytes(out)

    def _request(self, req: bytes) -> None:
        if not req:
            return
        sid = req[0]
        if self.kernel:
            if self.clock.now < self._alive_at:
                return
            if sid == 0x1A and len(req) >= 2:
                self._emit(bytes([0x07, 0x5A, req[1]]) + b"SCPB")
            elif sid == 0x23 and len(req) >= 7:
                addr = int.from_bytes(req[1:5], "big")
                n = int.from_bytes(req[5:7], "big")
                self.read_log.append((addr, n))
                if addr in self.dead_addrs:
                    return
                src = self.wrong_addr_for.get(addr, addr)
                self._reply(b"\x63" + src.to_bytes(4, "big") + self._mem(src, n))
            elif sid == 0x11 and len(req) >= 2:
                if self.ignore_resets > 0:
                    self.ignore_resets -= 1
                    return
                self._emit(bytes([0x02, 0x51, req[1]]))
                self.kernel = False
                self.resets += 1
            return
        # stock OS / boot loader
        if sid == 0x10 and len(req) >= 2:
            self._reply(bytes([0x50, req[1]]))
        elif sid == 0x3E:
            self._reply(bytes([0x7E, req[1] if len(req) > 1 else 0]))
        elif req[:2] == b"\x1A\x90":
            self._reply(b"\x5A\x90" + TEST_VIN.encode("ascii"))
        elif sid == 0x1A:
            self._reply(bytes([0x7F, 0x1A, 0x31]))
        elif req[:2] == b"\x09\x04":
            self._reply(b"\x49\x04\x02" + TEST_CALS)
        elif req[:2] == b"\x27\x01":
            from gm5byte_key import BENCH_SEED_E92A

            self._reply(b"\x67\x01" + BENCH_SEED_E92A)
        elif req[:2] == b"\x27\x02":
            from gm5byte_key import BENCH_KEY_E92A

            if req[2:] == BENCH_KEY_E92A:
                self._reply(b"\x67\x02")
            else:
                self._reply(bytes([0x7F, 0x27, 0x35]))
        elif sid == 0x34:
            self._reply(b"\x74")
        elif sid == 0x36 and len(req) >= 2:
            self._reply(b"\x76")
            if req[1] == 0x80:
                self.kernel = True
                self.kernel_uploads += 1
                self._alive_at = self.clock.now + self.slow_start_s
        elif sid == 0x23:
            self._reply(bytes([0x7F, 0x23, 0x31]))
        elif sid == 0x11:
            self._reply(bytes([0x51, req[1] if len(req) > 1 else 1]))
            self.resets += 1
        else:
            self._reply(bytes([0x7F, sid, 0x11]))
