"""Scan, identity and PID decoding against modules that follow J1979 / ISO 15765.

Each test names what the user saw before the 2026-12-28 review fix.
"""

from __future__ import annotations

import time

from _fakes import FakeModule, FakeVehicle, dtc_reply

from scantool_public.features import scan as scanfeat
from scantool_public.transport.adapter import CanFrame, DemoTransport
from scantool_public.transport.obd import ObdClient, decode_dtcs

P0101 = (0x01, 0x01)
P0171 = (0x01, 0x71)
P0300 = (0x03, 0x00)
P0420 = (0x04, 0x20)
P0700 = (0x07, 0x00)

SUPPORTED = b"\x41\x00\xBE\x3F\xA8\x13"
MIL_ON_4 = b"\x41\x01\x84\x07\xE5\x00"
MIL_OFF_1 = b"\x41\x01\x01\x07\xE5\x00"


def _ecm(extra: dict[bytes, bytes] | None = None) -> FakeModule:
    replies = {
        b"\x01\x00": SUPPORTED,
        b"\x01\x01": MIL_ON_4,
        b"\x03": dtc_reply(0x43, [P0300]),
        b"\x07": dtc_reply(0x47, []),
        b"\x0A": dtc_reply(0x4A, []),
        b"\x01\x0C": b"\x41\x0C\x0C\x80",  # 800 rpm
    }
    replies.update(extra or {})
    return FakeModule(0x7E0, replies)


def _tcm(extra: dict[bytes, bytes] | None = None) -> FakeModule:
    replies = {
        b"\x01\x00": b"\x41\x00\x80\x00\x00\x00",
        b"\x01\x01": b"\x41\x01\x00\x00\x00\x00",
        b"\x03": dtc_reply(0x43, [P0700]),
        b"\x07": dtc_reply(0x47, []),
        b"\x0A": dtc_reply(0x4A, []),
    }
    replies.update(extra or {})
    return FakeModule(0x7E1, replies)


def _codes(items: list[dict]) -> list[str]:
    return [x["code"] for x in items]


# ---- DTCs --------------------------------------------------------------
def test_module_with_four_codes_shows_all_four():
    """Before: three or more codes need a multi-frame reply. The tool sent no
    flow control and dropped the first frame, so the list came back empty."""
    car = FakeVehicle([_ecm({b"\x03": dtc_reply(0x43, [P0101, P0171, P0300, P0420])})])
    got = ObdClient(car).read_dtcs()
    assert _codes(got["stored"]) == ["P0101", "P0171", "P0300", "P0420"]
    assert any(arb == 0x7E0 and data[0] == 0x30 for arb, data in car.sent), "no flow control sent"


def test_decode_dtcs_reads_a_multi_frame_reply():
    frames = [bytes.fromhex("100a430401010171"), bytes.fromhex("2103000420000000")]
    assert decode_dtcs(frames) == ["P0101", "P0171", "P0300", "P0420"]


def test_decode_dtcs_more_than_32_codes_keeps_alignment():
    codes = [(0x01, i) for i in range(1, 35)]
    payload = dtc_reply(0x43, codes)
    frames = [bytes([0x10 | (len(payload) >> 8), len(payload) & 0xFF]) + payload[:6]]
    rest, sn = payload[6:], 1
    while rest:
        frames.append((bytes([0x20 | (sn & 0x0F)]) + rest[:7]).ljust(8, b"\x00"))
        rest, sn = rest[7:], sn + 1
    got = decode_dtcs(frames)
    assert len(got) == 34 and got[0] == "P0101" and got[-1] == "P0122"


def test_engine_list_does_not_take_the_transmission_codes():
    """Before: the engine was asked on the functional ID, every module's
    answer was merged, and P0700 showed under Engine as well."""
    car = FakeVehicle([_ecm(), _tcm()])
    report = scanfeat.run_scan(ObdClient(car))
    by_tx = {m["txid"]: m for m in report["modules"]}
    assert _codes(by_tx[0x7E0]["dtcs"]["stored"]) == ["P0300"]
    assert _codes(by_tx[0x7E1]["dtcs"]["stored"]) == ["P0700"]
    assert report["count"] == 2


# ---- freeze frame ------------------------------------------------------
def test_freeze_frame_follows_j1979_frame_byte():
    """Before: the request had no frame number and the reply's frame number
    was read as data. P0300 showed as P0003 and 800 rpm as 3 rpm."""
    ecm = _ecm(
        {
            b"\x02\x02\x00": b"\x42\x02\x00\x03\x00",
            b"\x02\x0C\x00": b"\x42\x0C\x00\x0C\x80",
            b"\x02\x05\x00": b"\x42\x05\x00\x82",
        }
    )
    ff = ObdClient(FakeVehicle([ecm])).read_freeze_frame()
    assert ff is not None
    assert ff["dtc"] == "P0300"
    assert ff["values"]["0C"]["value"] == 800.0
    assert ff["values"]["05"]["value"] == 90.0
    assert ff["values"]["0D"]["value"] is None  # not stored: shown as no answer


def test_demo_freeze_frame_uses_the_same_layout():
    demo = DemoTransport()
    demo.open()
    ff = ObdClient(demo).read_freeze_frame()
    assert ff and ff["dtc"] == "P0300"
    assert 800 <= ff["values"]["0C"]["value"] <= 1000


# ---- no answer is not a clean result -----------------------------------
def test_scan_of_a_silent_bus_is_not_reported_clean():
    """Before: key off or wrong speed gave '0 code(s), 1 module(s), MIL off'."""
    report = scanfeat.run_scan(ObdClient(FakeVehicle([])))
    assert report["answered"] is False
    assert report["modules"] == []
    text = scanfeat.format_report(report)
    assert "No module answered" in text
    assert "No diagnostic trouble codes" not in text


def test_mil_is_what_the_module_reported():
    """Before: any stored code forced 'MIL ON' although PID 01 said off."""
    car = FakeVehicle([_ecm({b"\x01\x01": MIL_OFF_1})])
    report = scanfeat.run_scan(ObdClient(car))
    assert report["mil_known"] is True
    assert report["mil"] is False
    assert report["modules"][0]["mil"] is False


def test_unanswered_pid01_is_not_printed_as_mil_off():
    ecm = _ecm()
    del ecm.replies[b"\x01\x01"]
    report = scanfeat.run_scan(ObdClient(FakeVehicle([ecm])))
    assert report["mil_known"] is False
    text = scanfeat.format_report(report)
    assert "MIL off" not in text
    assert "no answer" in text.lower()


# ---- identity ----------------------------------------------------------
def test_erased_vin_is_not_shown_as_text():
    """Before: 17 bytes of 0xFF passed isalnum() and showed as 17 'ÿ'."""
    ecm = _ecm({b"\x09\x02": b"\x49\x02\x01" + b"\xff" * 17, b"\x1A\x90": b"\x5A\x90" + b"\xff" * 17})
    assert ObdClient(FakeVehicle([ecm])).read_vin() == ""


def test_vin_reply_is_checked_against_the_request():
    """Before: any reply was scraped for letters. A late answer to another
    request could be shown as the VIN or as a calibration ID."""
    wrong = b"\x49\x0A\x01" + b"ECM1GARBAGE0000000000"
    ecm = _ecm({b"\x09\x02": wrong, b"\x09\x04": b"\x49\x02\x01" + b"TESTSCANT00L00002"})
    client = ObdClient(FakeVehicle([ecm]))
    assert client.read_vin() == ""
    assert client.read_cal_ids() == []


def test_good_vin_and_cal_ids_still_read():
    ecm = _ecm(
        {
            b"\x09\x02": b"\x49\x02\x01" + b"TESTSCANT00L00001",
            b"\x09\x04": b"\x49\x04\x02" + b"12696753" + b"12345678",
        }
    )
    client = ObdClient(FakeVehicle([ecm]))
    assert client.read_vin() == "TESTSCANT00L00001"
    assert client.read_cal_ids() == ["12696753", "12345678"]


def test_cvn_is_shown_without_the_count_byte():
    """Before: two CVNs showed as one run of hex starting with '02'."""
    ecm = _ecm({b"\x09\x06": b"\x49\x06\x02" + bytes.fromhex("11223344") + bytes.fromhex("A1B2C3D4")})
    assert ObdClient(FakeVehicle([ecm])).read_cvn() == "11223344 A1B2C3D4"


# ---- live data ---------------------------------------------------------
def test_pid_read_does_not_wait_out_the_timeout_on_a_busy_bus():
    """Before: other traffic kept the receive loop awake, so every PID took
    the full 0.4 s and a 10-PID log ran near 0.25 Hz whatever rate was set."""
    client = ObdClient(FakeVehicle([_ecm()], busy=True))
    t0 = time.time()
    assert client.read_pid(0x0C) == 800.0
    assert time.time() - t0 < 0.2


def test_engine_value_is_preferred_over_another_module():
    tcm = _tcm({b"\x01\x0C": b"\x41\x0C\x00\x00"})
    ecm = _ecm()
    car = FakeVehicle([tcm, ecm])  # transmission answers first
    assert ObdClient(car).read_pid(0x0C) == 800.0


def test_demo_timing_advance_is_a_plausible_idle_value():
    """Before: the demo byte was built for A-64, so it showed -26 degrees."""
    demo = DemoTransport()
    demo.open()
    assert ObdClient(demo).read_pid(0x0E) == 12.0


# ---- late, "wait" and refused answers ------------------------------------
class SlowVehicle(FakeVehicle):
    """Busy bus. delays: seconds before a module's first answer, by rxid.
    wait_for: (rxid, service) that is first answered with 7F xx 78."""

    def __init__(self, modules, *, delays=None, wait_for=None):
        super().__init__(modules, busy=True)
        self.delays = delays or {}
        self.wait_for = wait_for
        self.later: list[tuple[float, CanFrame]] = []

    def send(self, arbitration_id: int, data: bytes) -> None:
        super().send(arbitration_id, data)
        frames, now = list(self.q), time.time()
        self.q.clear()
        for fr in frames:
            due = now + self.delays.get(fr.arbitration_id, 0.0)
            if self.wait_for == (fr.arbitration_id, bytes(data)[1]):
                pend = bytes([0x03, 0x7F, bytes(data)[1], 0x78, 0, 0, 0, 0])
                self.q.append(CanFrame(fr.arbitration_id, pend, now))
                due = now + 0.8
            self.later.append((due, fr))

    def recv(self, timeout: float):
        now = time.time()
        for i, (due, fr) in enumerate(self.later):
            if due <= now and not self.q:
                del self.later[i]
                return fr
        return super().recv(timeout)


def test_module_that_answers_late_on_a_busy_bus_stays_in_the_scan():
    """A short quiet time after the first answer dropped the slower module:
    the engine was missing and the report said MIL off."""
    bus = SlowVehicle([_ecm(), _tcm()], delays={0x7E8: 0.12})
    report = scanfeat.run_scan(ObdClient(bus))
    assert [m["txid"] for m in report["modules"]] == [0x7E0, 0x7E1]
    assert _codes(report["modules"][0]["dtcs"]["stored"]) == ["P0300"]
    assert report["mil"] is True


def test_response_pending_is_not_taken_as_no_codes():
    bus = SlowVehicle([_ecm()], wait_for=(0x7E8, 0x03))
    client = ObdClient(bus)
    assert _codes(client.read_dtcs()["stored"]) == ["P0300"]
    assert "stored" not in client.dtc_unanswered


def test_refused_code_request_is_not_shown_as_clean():
    bus = FakeVehicle([_ecm({b"\x03": bytes([0x7F, 0x03, 0x22])})])
    report = scanfeat.run_scan(ObdClient(bus))
    assert report["count"] == 0
    assert any("not a clean result" in n for n in report["notes"])
    assert "not a clean result" in scanfeat.format_report(report)
