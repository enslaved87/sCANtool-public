"""Serial OBD adapter (ELM327 type) against a text adapter that behaves as set
up by this tool: spaces off (ATS0), headers on (ATH1), own flow control."""

from __future__ import annotations

from _fakes import FakeModule, FakeSerial, dtc_reply

from scantool_public.features import scan as scanfeat
from scantool_public.transport.adapter import FUNCTIONAL_ID
from scantool_public.transport.elm327 import Elm327Transport, parse_elm_frames, parse_elm_payload
from scantool_public.transport.obd import ObdClient

ECM_CALS = b"\x49\x04\x02" + b"12696753" + b"12345678"
TCM_CALS = b"\x49\x04\x01" + b"24269102"


def _ecm() -> FakeModule:
    return FakeModule(
        0x7E0,
        {
            b"\x01\x00": b"\x41\x00\xBE\x3F\xA8\x13",
            b"\x01\x01": b"\x41\x01\x84\x07\xE5\x00",
            b"\x01\x0C": b"\x41\x0C\x0C\x80",
            b"\x03": dtc_reply(0x43, [(0x01, 0x01), (0x01, 0x71), (0x03, 0x00), (0x04, 0x20)]),
            b"\x07": dtc_reply(0x47, []),
            b"\x0A": dtc_reply(0x4A, []),
            b"\x09\x02": b"\x49\x02\x01" + b"TESTSCANT00L00001",
            b"\x09\x04": ECM_CALS,
        },
    )


def _tcm() -> FakeModule:
    return FakeModule(
        0x7E1,
        {
            b"\x01\x00": b"\x41\x00\x80\x00\x00\x00",
            b"\x01\x01": b"\x41\x01\x00\x00\x00\x00",
            b"\x03": dtc_reply(0x43, [(0x07, 0x00)]),
            b"\x07": dtc_reply(0x47, []),
            b"\x0A": dtc_reply(0x4A, []),
            b"\x09\x02": b"\x49\x02\x01" + b"TESTSCANT00L00001",
            b"\x09\x04": TCM_CALS,
        },
    )


def _adapter(modules) -> tuple[Elm327Transport, FakeSerial]:
    ser = FakeSerial(modules)
    t = Elm327Transport(port="TEST")
    t._ser = ser
    t._hdr = FUNCTIONAL_ID
    return t, ser


def test_reply_lines_without_spaces_are_parsed():
    """Before: the tool turns spaces off, then needed a space after the
    3-digit header. Every reply decoded to nothing."""
    assert parse_elm_frames("7E8064100BE3FA813\r\r>") == [
        (0x7E8, bytes.fromhex("064100BE3FA81300"))
    ]
    assert parse_elm_frames("7E804410C0C80\r7E904410C0000\r\r>") == [
        (0x7E8, bytes.fromhex("04410C0C80000000")),
        (0x7E9, bytes.fromhex("04410C0000000000")),
    ]


def test_spaced_lines_still_parse():
    assert parse_elm_frames("7E8 06 41 00 BE 3F A8 13 \r\r>") == [
        (0x7E8, bytes.fromhex("064100BE3FA81300"))
    ]


def test_two_modules_are_not_joined_into_one_calibration_id():
    """Before: both modules' multi-frame replies were joined in arrival
    order. The result was a calibration ID that exists in neither module."""
    blob = (
        "7E81013490402313236\r"
        "7E9100B490401323432\r"
        "7E82139363735333132\r"
        "7E92136393130320000\r"
        "7E82233343536373800\r\r>"
    )
    assert parse_elm_payload(blob, rxid=0x7E8) == ECM_CALS
    assert parse_elm_payload(blob, rxid=0x7E9) == TCM_CALS
    assert parse_elm_payload(blob) in (ECM_CALS, TCM_CALS)


def test_identity_over_serial_adapter_reads_the_engine_module():
    t, _ser = _adapter([_ecm(), _tcm()])
    client = ObdClient(t)
    assert client.read_vin() == "TESTSCANT00L00001"
    assert client.read_cal_ids() == ["12696753", "12345678"]


def test_scan_over_serial_adapter_keeps_modules_apart():
    t, _ser = _adapter([_ecm(), _tcm()])
    report = scanfeat.run_scan(ObdClient(t))
    by_tx = {m["txid"]: m for m in report["modules"]}
    assert [x["code"] for x in by_tx[0x7E0]["dtcs"]["stored"]] == ["P0101", "P0171", "P0300", "P0420"]
    assert [x["code"] for x in by_tx[0x7E1]["dtcs"]["stored"]] == ["P0700"]
    assert report["live"]["0C"]["value"] == 800.0


def test_receive_filter_is_cleared_for_the_next_functional_request():
    """Before: after one physical request the adapter kept its receive
    filter. Later requests only heard that one module."""
    t, ser = _adapter([_ecm(), _tcm()])
    tcm = ObdClient(t, txid=0x7E1, rxid=0x7E9)
    tcm.read_monitor_status(functional=False)
    assert ser.cra == 0x7E9
    assert ObdClient(t).read_pid(0x0C) == 800.0
    assert ser.cra is None


def test_flow_control_is_not_typed_into_the_adapter_as_a_request():
    """Before: a flow-control frame handed to send() went out as the OBD
    request 00 00 00 00 00 00 00."""
    t, ser = _adapter([_ecm()])
    before = len(ser.commands)
    t.send(0x7E0, bytes([0x30, 0, 0, 0, 0, 0, 0, 0]))
    assert ser.commands[before:] == []


def test_old_frames_do_not_answer_a_new_request():
    t, _ser = _adapter([_ecm()])
    t.send(FUNCTIONAL_ID, bytes([0x02, 0x01, 0x0C, 0, 0, 0, 0, 0]))
    t.send(FUNCTIONAL_ID, bytes([0x02, 0x01, 0x00, 0, 0, 0, 0, 0]))
    first = t.recv(0.0)
    assert first is not None and first.data[2] == 0x00
    assert t.recv(0.0) is None
