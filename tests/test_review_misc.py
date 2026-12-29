"""Adapter list, prefs, PID scaling, key modules."""

from __future__ import annotations

import json

import pytest

from scantool_public.transport.obd import decode_pid, pid_catalog


# ---- every PID in the datalog list against SAE J1979 --------------------
SAE = {
    # pid: (bytes A[,B], expected value, units)
    "04": (b"\xFF", 100.0, "%"),
    "05": (b"\x82", 90.0, "°C"),
    "06": (b"\x00", -100.0, "%"),
    "07": (b"\xFF", 99.21875, "%"),
    "0B": (b"\x65", 101.0, "kPa"),
    "0C": (b"\x1A\xF8", 1726.0, "rpm"),
    "0D": (b"\x78", 120.0, "km/h"),
    "0E": (b"\x90", 8.0, "°"),
    "0F": (b"\x00", -40.0, "°C"),
    "10": (b"\x04\xB0", 12.0, "g/s"),
    "11": (b"\x80", 128 * 100 / 255, "%"),
    "1C": (b"\x01", 1.0, ""),
    "1F": (b"\x01\x2C", 300.0, "s"),
    "21": (b"\x5B\xA0", 23456.0, "km"),
    "2F": (b"\x80", 128 * 100 / 255, "%"),
    "30": (b"\x03", 3.0, ""),
    "31": (b"\xFF\xFF", 65535.0, "km"),
    "42": (b"\x33\x90", 13.2, "V"),
    "44": (b"\x80\x00", 1.0, ""),
    "45": (b"\xFF", 100.0, "%"),
    "46": (b"\x3E", 22.0, "°C"),
    "5C": (b"\x87", 95.0, "°C"),
}


def test_every_listed_pid_is_checked():
    assert set(pid_catalog()["pids"]) == set(SAE)


@pytest.mark.parametrize("hex_pid", sorted(SAE))
def test_pid_scaling_matches_sae_j1979(hex_pid):
    raw, want, units = SAE[hex_pid]
    spec = pid_catalog()["pids"][hex_pid]
    assert decode_pid(int(hex_pid, 16), raw) == pytest.approx(want, abs=1e-6)
    assert spec.get("units", "") == units
    assert int(spec.get("bytes") or 1) == len(raw)


def test_short_reply_gives_no_value_not_a_guess():
    assert decode_pid(0x0C, b"\x1A") is None


# ---- adapter list -------------------------------------------------------
def test_network_and_virtual_buses_are_not_offered_for_flash_work():
    """Before: python-can's UDP multicast bus was listed as a real raw-CAN
    adapter that E92 read and write would accept."""
    from scantool_public.transport import adapter
    from scantool_public.transport.catalog import supports_e92_read

    for iface in ("udp_multicast", "virtual"):
        for spec in adapter._detect_interface(iface):
            assert spec["virtual"] is True
            assert not supports_e92_read(spec)


# ---- prefs --------------------------------------------------------------
def test_damaged_prefs_file_cannot_stop_the_program_starting(tmp_path, monkeypatch):
    """Before: a wrong type in prefs.json ("bitrate": "fast") raised
    ValueError while the main window was built, on every start."""
    import scantool_public.prefs as prefs

    path = tmp_path / "prefs.json"
    path.write_text(
        json.dumps({"bitrate": "fast", "datalog_hz": [5], "adapter_kind": "kvaser", "adapter_channel": 0}),
        encoding="utf-8",
    )
    monkeypatch.setattr(prefs, "PREFS_PATH", path)
    doc = prefs.load_prefs()
    assert doc["bitrate"] == 500_000
    assert doc["datalog_hz"] == 5.0
    assert doc["adapter_kind"] == "kvaser"
    assert int(doc["bitrate"]) and float(doc["datalog_hz"])


# ---- key modules: own vectors only --------------------------------------
def test_two_byte_key_matches_its_documented_vector():
    from scantool_public.paths import add_vendor_to_path

    add_vendor_to_path()
    import gm2byte_key as k2

    assert k2.derive_e92_early_key(k2.BENCH_SEED_E92_EARLY) == k2.BENCH_KEY_E92_EARLY
    assert k2.derive_e92_early_key(bytes([0x8B, 0x3A])) == k2.BENCH_KEY_E92_EARLY
    with pytest.raises(ValueError):
        k2.derive_e92_early_key(b"\x8B")


def test_five_byte_key_rejects_a_wrong_seed_length():
    from scantool_public.paths import add_vendor_to_path

    add_vendor_to_path()
    import gm5byte_key as k5

    with pytest.raises(ValueError):
        k5.compute_key(b"\x01\x02\x03\x04")
