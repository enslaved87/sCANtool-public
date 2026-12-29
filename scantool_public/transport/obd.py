"""Generic OBD-II (SAE J1979) request / decode. Physical 0x7E0 / functional 0x7DF."""

from __future__ import annotations

import json
import re
import time
from pathlib import Path

from .adapter import FUNCTIONAL_ID, PHYSICAL_REQ, PHYSICAL_RSP, CanFrame, Transport
from .isotp_lite import isotp_request

_DATA = Path(__file__).resolve().parents[1] / "data"

_CAL_DIGITS = re.compile(r"\d{7,8}")

_CONTINUOUS = ((0, "Misfire"), (1, "Fuel system"), (2, "Components"))
_SPARK_MONITORS = (
    (0, "Catalyst"),
    (1, "Heated catalyst"),
    (2, "EVAP"),
    (3, "Secondary air"),
    (4, "A/C refrigerant"),
    (5, "O2 sensor"),
    (6, "O2 heater"),
    (7, "EGR/VVT"),
)
_COMPRESSION_MONITORS = (
    (0, "NMHC catalyst"),
    (1, "NOx aftertreatment"),
    (3, "Boost pressure"),
    (5, "Exhaust gas sensor"),
    (6, "PM filter"),
    (7, "EGR/VVT"),
)
_OBD_STANDARDS = {
    1: "OBD-II (CARB)",
    2: "OBD (federal)",
    3: "OBD and OBD-II",
    4: "OBD-I",
    5: "Not OBD compliant",
    6: "EOBD",
    7: "EOBD and OBD-II",
    8: "EOBD and OBD",
    9: "EOBD, OBD and OBD-II",
    10: "JOBD",
    11: "JOBD and OBD-II",
    12: "JOBD and EOBD",
    13: "JOBD, EOBD and OBD-II",
    17: "EMD",
    18: "EMD+",
    20: "HD OBD",
    21: "WWH-OBD",
    34: "OBD, OBD-II, HD OBD",
}

ECU_NAMES = {
    0x7E0: "Engine",
    0x7E1: "Transmission",
    0x7E2: "Module 7E2",
    0x7E3: "Module 7E3",
    0x7E4: "Module 7E4",
    0x7E5: "Module 7E5",
    0x7E6: "Module 7E6",
    0x7E7: "Module 7E7",
}


def _load_json(name: str) -> dict:
    path = _DATA / name
    if not path.is_file():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


_PIDS = _load_json("pids.json")
_DTC_NAMES = _load_json("dtc_names.json")


def pid_catalog() -> dict:
    return _PIDS


def dtc_name(code: str) -> str:
    return str(_DTC_NAMES.get(code) or "")


def ecu_label(txid: int) -> str:
    return ECU_NAMES.get(int(txid), f"0x{int(txid):03X}")


def split_cal_ids(source: bytes | str) -> list[str]:
    """Split Mode 09 PID 04 into individual CAL IDs.

    Adjacent 8-digit CAL IDs concatenated or sliced from the middle are not
    an OS number. Never do that.
    """
    if isinstance(source, (bytes, bytearray)):
        raw = bytes(source)
        if len(raw) >= 2 and raw[0] == 0x49 and raw[1] == 0x04:
            rest = raw[2:]
            if rest and rest[0] <= 0x10:
                rest = rest[1:]
            raw = rest
        text = "".join(chr(b) for b in raw if 32 <= b < 127)
    else:
        text = str(source or "")
    digits = "".join(ch for ch in text if ch.isdigit())
    found = _CAL_DIGITS.findall(digits)
    out: list[str] = []
    for item in found:
        if item not in out:
            out.append(item)
    return out


def decode_pid(pid: int, payload: bytes) -> float | None:
    """payload is the data bytes after 41 <pid>."""
    spec = (_PIDS.get("pids") or {}).get(f"{pid:02X}")
    if not spec:
        if not payload:
            return None
        if len(payload) == 1:
            return float(payload[0])
        return float((payload[0] << 8) | payload[1])
    n = int(spec.get("bytes") or 1)
    raw = payload[:n]
    if len(raw) < n:
        return None
    value = raw[0] if n == 1 else (raw[0] << 8) | raw[1]
    scale = float(spec.get("scale") or 1)
    div = float(spec.get("div") or 1)
    offset = float(spec.get("offset") or 0)
    return value * scale / div + offset


def format_pid(pid: int, value: float | None) -> str:
    spec = (_PIDS.get("pids") or {}).get(f"{pid:02X}") or {}
    name = spec.get("name") or f"PID {pid:02X}"
    units = spec.get("units") or ""
    if value is None:
        return f"{name}: —"
    if pid == 0x1C:
        label = _OBD_STANDARDS.get(int(value), f"standard {int(value)}")
        return f"{name}: {label}"
    if pid == 0x1F:
        secs = int(value)
        return f"{name}: {secs // 60} min {secs % 60} s"
    if abs(value) >= 100:
        num = f"{value:.0f}"
    elif abs(value) >= 10:
        num = f"{value:.1f}"
    else:
        num = f"{value:.2f}"
    return f"{name}: {num} {units}".strip()


def decode_dtc_pair(a: int, b: int) -> str:
    first = (a >> 6) & 0x03
    prefix = "PCBU"[first]
    d1 = (a >> 4) & 0x03
    d2 = a & 0x0F
    return f"{prefix}{d1}{d2:X}{b:02X}"


def reassemble(frames: list[CanFrame]) -> dict[int, list[bytes]]:
    """ISO-TP payloads per answering module, in arrival order.

    2026-12-28: answers were decoded as one stream. Two modules answering
    the same request, or a reply longer than one frame, were mixed or lost.
    A multi-frame reply that never completed is returned as far as it came.
    """
    done: dict[int, list[bytes]] = {}
    open_buf: dict[int, bytearray] = {}
    open_need: dict[int, int] = {}
    for fr in frames:
        arb = int(fr.arbitration_id)
        data = bytes(fr.data)
        if not data:
            continue
        kind = data[0] >> 4
        if kind == 1 and len(data) >= 3:
            open_need[arb] = ((data[0] & 0x0F) << 8) | data[1]
            open_buf[arb] = bytearray(data[2:8])
            continue
        if kind == 2:
            if arb in open_buf:
                open_buf[arb].extend(data[1:8])
                if len(open_buf[arb]) >= open_need[arb]:
                    done.setdefault(arb, []).append(bytes(open_buf.pop(arb)[: open_need.pop(arb)]))
            continue
        if kind == 3:
            continue
        n = data[0] & 0x0F
        if kind == 0 and 1 <= n <= 7:
            body = data[1 : 1 + n]
        else:
            body = data  # no length byte in front (some serial adapters)
        done.setdefault(arb, []).append(bytes(body))
    for arb, buf in open_buf.items():
        done.setdefault(arb, []).append(bytes(buf[: open_need[arb]]))
    return done


def incomplete_replies(frames: list[CanFrame]) -> set[int]:
    """Modules whose multi-frame reply stopped before its stated length."""
    need: dict[int, int] = {}
    have: dict[int, int] = {}
    for fr in frames:
        arb = int(fr.arbitration_id)
        data = bytes(fr.data)
        if not data:
            continue
        kind = data[0] >> 4
        if kind == 1 and len(data) >= 3:
            need[arb] = ((data[0] & 0x0F) << 8) | data[1]
            have[arb] = len(data[2:8])
        elif kind == 2 and arb in need:
            have[arb] += len(data[1:8])
    return {arb for arb in need if have[arb] < need[arb]}


def _dtcs_from_payload(blob: bytes, pos_sid: int, codes: list[str]) -> None:
    if not blob or blob[0] != pos_sid:
        return
    rest = blob[1:]
    # CAN replies carry a count byte first. Trust it when it fits the length
    # (so 33 or more codes stay aligned), else fall back to the old guess.
    if rest and len(rest) - 1 >= 2 * rest[0] and (len(rest) - 1 - 2 * rest[0]) < 7:
        pairs = rest[1 : 1 + 2 * rest[0]]
    elif len(blob) > 2 and blob[1] <= 0x20:
        pairs = blob[2:]
    else:
        pairs = rest
    for i in range(0, len(pairs) - 1, 2):
        a, b = pairs[i], pairs[i + 1]
        if a == 0 and b == 0:
            continue
        code = decode_dtc_pair(a, b)
        if code not in codes:
            codes.append(code)


def decode_dtcs(frames: list[bytes], *, pos_sid: int = 0x43) -> list[str]:
    """Parse mode 03/07/0A replies of one module, single- or multi-frame.

    2026-12-28: a multi-frame reply (three or more codes) was only decoded
    if a single frame happened to follow it, so it usually gave no codes.
    """
    codes: list[str] = []
    wrapped = [CanFrame(0, bytes(d)) for d in frames if d]
    for payloads in reassemble(wrapped).values():
        for blob in payloads:
            _dtcs_from_payload(blob, pos_sid, codes)
    return codes


def decode_monitor_status(payload: bytes) -> dict:
    """Mode 01 PID 01 — MIL, stored-count, readiness monitors."""
    if len(payload) < 4:
        # 2026-12-28: "answered" lets callers tell no reply from MIL off.
        return {
            "answered": False,
            "mil": False,
            "dtc_count": 0,
            "available": [],
            "ready": [],
            "not_ready": [],
            "raw": "",
        }
    a, b, c, d = payload[0], payload[1], payload[2], payload[3]
    available: list[str] = []
    ready: list[str] = []
    not_ready: list[str] = []
    rows: list[dict] = []
    compression = bool(b & 0x08)
    for bit, name in _CONTINUOUS:
        avail = bool(b & (1 << bit))
        incomplete = bool(b & (1 << (bit + 4)))
        if avail:
            available.append(name)
            (not_ready if incomplete else ready).append(name)
        rows.append(
            {
                "name": name,
                "group": "continuous",
                "available": avail,
                "complete": bool(avail and not incomplete),
                "status": (
                    "not supported" if not avail else ("incomplete" if incomplete else "complete")
                ),
            }
        )
    extras = _COMPRESSION_MONITORS if compression else _SPARK_MONITORS
    for bit, name in extras:
        avail = bool(c & (1 << bit))
        incomplete = bool(d & (1 << bit))
        if avail:
            available.append(name)
            (not_ready if incomplete else ready).append(name)
        rows.append(
            {
                "name": name,
                "group": "once-per-trip",
                "available": avail,
                "complete": bool(avail and not incomplete),
                "status": (
                    "not supported" if not avail else ("incomplete" if incomplete else "complete")
                ),
            }
        )
    return {
        "answered": True,
        "mil": bool(a & 0x80),
        "dtc_count": int(a & 0x7F),
        "ignition": "compression" if compression else "spark",
        "available": available,
        "ready": ready,
        "not_ready": not_ready,
        "rows": rows,
        "raw": f"{a:02X} {b:02X} {c:02X} {d:02X}",
    }


def decode_vin_payload(frames: list[bytes]) -> str:
    """Assemble mode 09 PID 02 VIN from one or more CAN frames."""
    chunks: list[bytes] = []
    for data in frames:
        if not data:
            continue
        if data[0] >> 4 == 1:
            chunks.append(data[2:])
        elif data[0] >> 4 == 2:
            chunks.append(data[1:])
        elif len(data) >= 5 and data[1] == 0x49 and data[2] == 0x02:
            chunks.append(data[3:])
        elif len(data) >= 4 and data[0] == 0x49:
            chunks.append(data[1:])
    blob = b"".join(chunks)
    # 49 02 01 + VIN
    if len(blob) >= 3 and blob[0] == 0x49 and blob[1] == 0x02:
        blob = blob[3:] if blob[2] <= 0x10 else blob[2:]
    text = "".join(chr(b) for b in blob if 32 <= b < 127)
    # VIN is 17 alphanumeric
    cleaned = "".join(c for c in text if c.isalnum())
    return cleaned[:17]


def decode_ascii_info(frames: list[bytes], *, pid: int) -> str:
    chunks: list[bytes] = []
    for data in frames:
        if not data:
            continue
        if data[0] >> 4 == 1:
            chunks.append(data[2:])
        elif data[0] >> 4 == 2:
            chunks.append(data[1:])
        elif len(data) >= 4 and data[1] == 0x49:
            chunks.append(data[2:])
    blob = b"".join(chunks)
    if len(blob) >= 3 and blob[0] == 0x49 and blob[1] == pid:
        blob = blob[3:] if blob[2] <= 0x10 else blob[2:]
    return "".join(chr(b) for b in blob if 32 <= b < 127).strip()


def _ascii_from_uds(frames: list[bytes]) -> str:
    blob = b""
    for data in frames:
        if not data:
            continue
        if data[0] >> 4 == 1:
            blob += data[2:]
        elif data[0] >> 4 == 2:
            blob += data[1:]
        else:
            pci = data[0]
            body = data[1 : 1 + pci] if pci < 8 else data[1:]
            blob += body
    # strip SID+sub
    if len(blob) >= 2 and blob[0] in (0x5A, 0x62):
        blob = blob[2:]
    return "".join(chr(b) for b in blob if 32 <= b < 127)


_FLOW_CONTROL = bytes([0x30, 0x00, 0x00, 0, 0, 0, 0, 0])


def _is_vin_text(text: str) -> bool:
    return len(text) == 17 and text.isascii() and text.isalnum()


def _sf_payload(data: bytes) -> bytes:
    """Reply bytes of one frame without the length byte or padding."""
    if not data:
        return b""
    n = data[0] & 0x0F
    if (data[0] >> 4) == 0 and 1 <= n <= 7:
        return bytes(data[1 : 1 + n])
    return bytes(data)


class ObdClient:
    def __init__(self, transport: Transport, txid: int = PHYSICAL_REQ, rxid: int = PHYSICAL_RSP):
        self.t = transport
        self.txid = int(txid)
        self.rxid = int(rxid)

    def _drain_stale(self) -> None:
        """2026-12-28: drop frames left from an earlier request so a late
        answer is not taken as the answer to this one."""
        end = time.time() + 0.02
        for _ in range(2000):
            if self.t.recv(0.0) is None or time.time() > end:
                break

    def request_frames(
        self,
        mode: int,
        pid: int | None = None,
        *,
        timeout: float = 0.6,
        functional: bool = True,
        stop_when=None,
        wait_all: bool = False,
        must_hear: int | None = None,
    ) -> list[CanFrame]:
        """Send one request and collect the answers.

        A short silence after the last answer ends the wait. wait_all listens
        for the whole timeout instead. must_hear keeps listening until that
        module has answered or the timeout is over.
        """
        if pid is None:
            body = bytes([0x01, mode])
        elif mode == 0x02:
            # 2026-12-28: SAE J1979 service 02 carries a frame number after
            # the PID. Without it strict modules do not answer.
            body = bytes([0x03, mode, pid, 0x00])
        else:
            body = bytes([0x02, mode, pid])
        frame = body.ljust(8, b"\x00")
        dest = FUNCTIONAL_ID if functional else self.txid
        prepare = getattr(self.t, "prepare_obd", None)
        if callable(prepare):
            try:
                prepare(dest, None if functional else self.rxid)
            except Exception:
                pass
        self._drain_stale()
        self.t.send(dest, frame)
        replies: list[CanFrame] = []
        own_flow_control = bool(getattr(self.t, "own_flow_control", False))
        open_need: dict[int, int] = {}
        heard: set[int] = set()
        holding: set[int] = set()  # modules that said "wait" (7F xx 78)
        end = time.time() + timeout
        hard_end = end + 10.0
        last = 0.0
        quiet = 0.07
        while time.time() < end:
            # 2026-12-28: the quiet test used to run only when recv() timed
            # out. Other traffic on the bus kept it from running, so every
            # request waited its whole timeout.
            if (
                replies
                and not open_need
                and not holding
                and not wait_all
                and (must_hear is None or must_hear in heard)
                and (time.time() - last) > quiet
            ):
                break
            msg = self.t.recv(min(0.06, max(0.0, end - time.time())))
            if msg is None:
                continue
            arb = msg.arbitration_id
            if not (PHYSICAL_RSP <= arb <= 0x7EF):
                continue
            if not functional and arb != self.rxid:
                continue
            data = bytes(msg.data)
            if data[:4] == bytes([0x03, 0x7F, mode, 0x78]):
                # 2026-12-28: "response pending" is not the answer. The module
                # may take up to 5 s more. The quiet test used to end the wait
                # here, and the module's codes were lost.
                holding.add(arb)
                end = min(max(end, time.time() + 5.0), hard_end)
                continue
            holding.discard(arb)
            heard.add(arb)
            replies.append(msg)
            last = time.time()
            kind = data[0] >> 4 if data else 0
            if kind == 1 and len(data) >= 3:
                # 2026-12-28: a first frame needs flow control or the module
                # never sends the rest (three or more codes, VIN, CAL IDs).
                open_need[arb] = (((data[0] & 0x0F) << 8) | data[1]) - len(data[2:8])
                if not own_flow_control:
                    try:
                        self.t.send(arb - 8, _FLOW_CONTROL)
                    except Exception:
                        pass
            elif kind == 2 and arb in open_need:
                open_need[arb] -= len(data[1:8])
                if open_need[arb] <= 0:
                    del open_need[arb]
            if stop_when is not None and stop_when(msg):
                break
        return replies

    def request(
        self,
        mode: int,
        pid: int | None = None,
        *,
        timeout: float = 0.6,
        functional: bool = True,
    ) -> list[bytes]:
        return [fr.data for fr in self.request_frames(mode, pid, timeout=timeout, functional=functional)]

    def _pid_payload(self, fr: CanFrame, mode: int, pid: int) -> bytes | None:
        """Data bytes of a PID reply, or None when the frame is something else."""
        body = _sf_payload(bytes(fr.data))
        pos = 0x40 | mode
        if len(body) < 2 or body[0] != pos or body[1] != pid:
            return None
        if mode == 0x02:
            # 42 <pid> <frame number> <data>. 2026-12-28: the frame number
            # was read as the first data byte.
            return body[3:] if len(body) >= 3 else b""
        return body[2:]

    def read_pid(
        self,
        pid: int,
        *,
        mode: int = 0x01,
        functional: bool | None = None,
        timeout: float = 0.4,
    ) -> float | None:
        if functional is None:
            functional = mode == 0x01 and self.txid == PHYSICAL_REQ

        def mine(fr: CanFrame) -> bool:
            return fr.arbitration_id == self.rxid and self._pid_payload(fr, mode, pid) is not None

        frames = self.request_frames(
            mode, pid, timeout=timeout, functional=functional, stop_when=mine
        )
        # 2026-12-28: take this client's module first. On a functional request
        # another module could answer first and its value was shown instead.
        ordered = [fr for fr in frames if fr.arbitration_id == self.rxid] + [
            fr for fr in frames if fr.arbitration_id != self.rxid
        ]
        for fr in ordered:
            payload = self._pid_payload(fr, mode, pid)
            if payload is not None:
                return decode_pid(pid, payload)
        return None

    def read_monitor_status(self, *, functional: bool | None = None) -> dict:
        if functional is None:
            functional = self.txid == PHYSICAL_REQ
        frames = self.request_frames(
            0x01, 0x01, timeout=0.4, functional=functional, must_hear=self.rxid
        )
        ordered = [fr for fr in frames if fr.arbitration_id == self.rxid] + [
            fr for fr in frames if fr.arbitration_id != self.rxid
        ]
        for fr in ordered:
            payload = self._pid_payload(fr, 0x01, 0x01)
            if payload is not None and len(payload) >= 4:
                return decode_monitor_status(payload[:4])
        return decode_monitor_status(b"")

    def read_freeze_frame(self) -> dict | None:
        frames = self.request_frames(0x02, 0x02, timeout=0.45, functional=False)
        dtc = ""
        for fr in frames:
            payload = self._pid_payload(fr, 0x02, 0x02)
            if payload is not None and len(payload) >= 2:
                dtc = decode_dtc_pair(payload[0], payload[1])
        if not dtc or dtc in {"P0000", "C0000", "B0000", "U0000"}:
            return None
        catalog = pid_catalog().get("pids") or {}
        values: dict[str, dict] = {}
        for hex_pid in ("0C", "0D", "05", "0B", "11", "04", "42"):
            pid = int(hex_pid, 16)
            value = self.read_pid(pid, mode=0x02, functional=False, timeout=0.3)
            values[hex_pid] = {
                "name": (catalog.get(hex_pid) or {}).get("name") or hex_pid,
                "value": value,
                "text": format_pid(pid, value),
            }
        return {"dtc": dtc, "name": dtc_name(dtc), "values": values}

    def discover_modules(self) -> list[dict]:
        """Modules that answered. Empty when nothing answered.

        2026-12-28: a silent bus used to return a placeholder engine module,
        and the scan then reported no codes and MIL off for it.
        """
        found: dict[int, dict] = {}
        # 2026-12-28: listen for the whole window. A module that answers later
        # than the short quiet time would be missing from the scan.
        for fr in self.request_frames(0x01, 0x00, timeout=0.4, functional=True, wait_all=True):
            if PHYSICAL_RSP <= fr.arbitration_id <= 0x7EF:
                tx = fr.arbitration_id - 8
                found[tx] = {"txid": tx, "rxid": fr.arbitration_id, "label": ecu_label(tx)}
        if not found:
            for tx in (0x7E0, 0x7E1):
                peer = ObdClient(self.t, txid=tx, rxid=tx + 8)
                if peer.request_frames(0x01, 0x00, timeout=0.22, functional=False):
                    found[tx] = {"txid": tx, "rxid": tx + 8, "label": ecu_label(tx)}
        return [found[k] for k in sorted(found)]

    def read_dtcs(self) -> dict[str, list[dict]]:
        out: dict[str, list[dict]] = {}
        self.dtc_incomplete: list[str] = []
        self.dtc_unanswered: list[str] = []
        for key, mode, pos in (
            ("stored", 0x03, 0x43),
            ("pending", 0x07, 0x47),
            ("permanent", 0x0A, 0x4A),
        ):
            frames = self.request_frames(
                mode,
                None,
                timeout=0.55,
                functional=self.txid == PHYSICAL_REQ,
                must_hear=self.rxid,
            )
            # 2026-12-28: keep only this module's answer. The functional
            # request is answered by every module, and their codes were all
            # listed under the engine.
            own = [fr for fr in frames if fr.arbitration_id == self.rxid]
            codes: list[str] = []
            blobs = reassemble(own).get(self.rxid, [])
            for blob in blobs:
                _dtcs_from_payload(blob, pos, codes)
            if not any(blob[:1] == bytes([pos]) for blob in blobs):
                self.dtc_unanswered.append(key)
            if self.rxid in incomplete_replies(own):
                self.dtc_incomplete.append(key)
            out[key] = [{"code": c, "name": dtc_name(c)} for c in codes]
        return out

    def clear_dtcs(self) -> bool:
        frames = self.request(0x04, None, timeout=1.0, functional=True)
        return any(len(d) >= 2 and d[1] == 0x44 for d in frames)

    def uds_request(self, payload: bytes, *, timeout: float = 1.2) -> bytes:
        """ISO-TP UDS on this client's physical pair (default 0x7E0 / 0x7E8)."""
        transact = getattr(self.t, "obd_transact", None)
        if callable(transact):
            # 2026-12-28: address this client's module. The serial adapter
            # used to send on whatever header was set last, so every module
            # answered and their frames were joined into one reply.
            prepare = getattr(self.t, "prepare_obd", None)
            if callable(prepare):
                try:
                    prepare(self.txid, self.rxid)
                except Exception:
                    pass
            try:
                raw = transact(payload, timeout=timeout, rxid=self.rxid)
                if raw:
                    return raw
            except Exception:
                pass
        try:
            self._drain_stale()
            return isotp_request(self.t, payload, txid=self.txid, rxid=self.rxid, timeout=timeout)
        except Exception:
            return b""

    def _info(self, pid: int) -> bytes | None:
        """Mode 09 data after 49 <pid>, or None when the reply is not for it.

        2026-12-28: replies were not checked against the request. A negative
        or late reply was scraped for digits and letters.
        """
        raw = self.uds_request(bytes([0x09, pid]))
        if len(raw) < 2 or raw[0] != 0x49 or raw[1] != pid:
            return None
        return raw[2:]

    def read_cal_ids(self) -> list[str]:
        data = self._info(0x04)
        if data is None:
            return []
        return split_cal_ids(bytes([0x49, 0x04]) + data)

    def read_calid(self) -> str:
        return " · ".join(self.read_cal_ids())

    def read_ecu_name(self) -> str:
        data = self._info(0x0A)
        if data is None:
            return ""
        raw = data[1:]
        if raw[:1] and raw[0] <= 0x10:
            raw = raw[1:]
        return "".join(chr(b) for b in raw if 32 <= b < 127).strip()

    def read_vin(self) -> str:
        data = self._info(0x02)
        if data is not None:
            raw = data[1:] if len(data) > 17 else data  # count byte, when present
            # 2026-12-28: ASCII only. chr(0xFF).isalnum() is True, so an
            # erased VIN showed as seventeen accented letters.
            cleaned = "".join(chr(b) for b in raw if b < 0x80 and chr(b).isalnum())
            if len(cleaned) >= 17 and _is_vin_text(cleaned[:17]):
                return cleaned[:17]
        # Some controllers answer $1A $90; $22 F190 is often NRC 31.
        return self.read_gm_vin()

    def read_cvn(self) -> str:
        """Mode 09 PID 06 — stored CS/CVN words, not a planted CVN."""
        data = self._info(0x06)
        if data is None:
            return ""
        # 2026-12-28: the count byte was shown as the first CVN byte.
        if data and len(data) - 1 == 4 * data[0]:
            words = data[1:]
            return " ".join(words[i : i + 4].hex().upper() for i in range(0, len(words), 4))
        return data.hex().upper()

    def read_gm_did(self, did: int) -> str:
        raw = self.uds_request(bytes([0x1A, did & 0xFF]))
        if len(raw) < 2 or raw[0] != 0x5A or raw[1] != (did & 0xFF):
            return ""
        return raw.hex()

    def read_gm_vin(self) -> str:
        for payload, head in (
            (bytes([0x1A, 0x90]), bytes([0x5A, 0x90])),
            (bytes([0x22, 0xF1, 0x90]), bytes([0x62, 0xF1, 0x90])),
        ):
            raw = self.uds_request(payload)
            if raw[: len(head)] != head:
                continue
            body = raw[len(head) :]
            cleaned = "".join(chr(b) for b in body if b < 0x80 and chr(b).isalnum())
            if len(cleaned) >= 17 and _is_vin_text(cleaned[:17]):
                return cleaned[:17]
        return ""
