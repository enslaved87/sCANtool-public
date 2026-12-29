"""E92 full read and shadow read against a frame-level fake.

The fake is a stock late E92 that takes the read kernel and then answers as
SCPB-R2e. It is not an ECU and not an emulation of one: it follows the
kernel's documented replies. Time is a fake clock, so waits cost nothing.
"""

from __future__ import annotations

import functools
import random

import pytest

from _fakes import ECC_HOLES, SHADOW_BASE, TEST_VIN, FakeClock, KernelBus

from scantool_public.paths import add_vendor_to_path

add_vendor_to_path()
import ecu_bin_extractor as ebx  # noqa: E402

SPAN = 0x40000  # first 256 KiB: both ECC holes are inside


def _flash() -> bytes:
    rng = random.Random(92)
    return bytes(rng.randrange(1, 255) for _ in range(SPAN))


def _expected(flash: bytes) -> bytes:
    buf = bytearray(flash)
    for lo, n in ECC_HOLES:
        buf[lo : lo + n] = b"\xff" * n
    return bytes(buf)


@pytest.fixture
def rig(monkeypatch, tmp_path):
    clock = FakeClock()
    monkeypatch.setattr(ebx, "time", clock)
    monkeypatch.setattr(ebx, "DEFAULT_OUTPUT_DIR", tmp_path / "reads")
    monkeypatch.setattr(ebx, "check_bus_contention", lambda **_k: ebx.BusContentionReport())
    flash = _flash()
    shadow = bytes((i * 7 + 3) & 0xFF or 1 for i in range(0x4000))
    bus = KernelBus(clock, flash, shadow)
    lines: list[str] = []
    ext = ebx.E92BinExtractor(bus, log=lines.append, detail_log=lines.append)
    # Read the first 256 KiB only: same code path, less test time.
    ext.read_flash = functools.partial(ext.read_flash, length=SPAN)
    return ext, bus, flash, lines, tmp_path


def _bins(folder) -> list:
    return sorted(p.name for p in (folder / "reads").glob("*") if p.is_file())


# ---- the normal case ----------------------------------------------------
def test_full_read_matches_the_chip_and_leaves_stock_running(rig):
    ext, bus, flash, _lines, tmp = rig
    res = ext.full_read(None, verify_os=None)
    assert res.ok, res.error
    assert res.data == _expected(flash)
    assert res.path.read_bytes() == _expected(flash)
    assert res.vin == TEST_VIN and res.os_id == "12696753"
    assert res.skipped_blocks == 2
    assert bus.kernel_uploads == 1 and bus.resets >= 1
    assert bus.kernel is False, "read kernel left in the ECU"
    # No request may touch an ECC hole.
    for addr, n in bus.read_log:
        for lo, ln in ECC_HOLES:
            assert addr + n <= lo or addr >= lo + ln, f"$23 0x{addr:X}+{n} covers a hole"
    assert TEST_VIN not in res.path.name


def test_double_read_passes_when_both_passes_agree(rig):
    ext, _bus, flash, _lines, _tmp = rig
    res = ext.full_read(None, verify_os=None, verify_double=True)
    assert res.ok, res.error
    assert res.data == _expected(flash)


# ---- a block that cannot be read ---------------------------------------
def test_unreadable_block_is_not_saved_as_a_good_dump(rig):
    """Before: a block that failed three times was filled with 0xFF, the read
    went on, and the file was saved under the normal name with 'ok'."""
    ext, bus, _flash_, lines, tmp = rig
    bus.dead_addrs.add(0x8000)
    res = ext.full_read(None, verify_os=None)
    assert res.ok is False
    assert "0x8000" in res.error.lower().replace("0x08000", "0x8000")
    assert res.path is None
    names = _bins(tmp)
    assert not any("FULLREAD" in n and n.endswith(".bin") for n in names), names
    assert res.partial_path is not None and not res.partial_path.name.endswith(".bin")
    assert bus.kernel is False, "read kernel left in the ECU"


def test_double_read_does_not_pass_two_identical_holes(rig):
    ext, bus, _flash_, _lines, _tmp = rig
    bus.dead_addrs.add(0x8000)
    res = ext.full_read(None, verify_os=None, verify_double=True)
    assert res.ok is False


def test_shadow_read_with_a_lost_block_shows_no_password(rig):
    """Before: the block holding NVPWD could be filled with 0xFF and the tool
    then showed 'FF FF FF FF FF FF FF FF (erased_ff)' as the password, and
    saved a 16 KiB *SHADOW*.bin that a clone would write to another ECU."""
    ext, bus, _flash_, _lines, tmp = rig
    ext.read_flash = ext.read_flash.func  # full default arguments again
    bus.dead_addrs.add(SHADOW_BASE + 0x3800)
    res = ext.full_read_shadow(None, verify_os=None)
    assert res.ok is False
    assert res.nvpwd_hex == "" and res.nvpwd_class == ""
    assert not any(n.endswith(".bin") for n in _bins(tmp)), _bins(tmp)


def test_shadow_read_good(rig):
    ext, bus, _flash_, _lines, tmp = rig
    ext.read_flash = ext.read_flash.func
    res = ext.full_read_shadow(None, verify_os=None)
    assert res.ok, res.error
    assert res.data == bus.shadow
    assert res.nvpwd_class == "custom"
    meta = res.sidecar_path.read_text(encoding="utf-8")
    assert str(tmp) not in meta, "personal folder path written into the sidecar"
    assert TEST_VIN not in meta


# ---- replies are checked against the request ---------------------------
def test_block_answer_for_another_address_is_refused(rig):
    """Before: the reply's address was not compared with the request. A late
    or misplaced answer was stored at the wrong place in the dump."""
    ext, bus, _flash_, _lines, _tmp = rig
    bus.kernel = True
    bus.wrong_addr_for[0x1000] = 0x2000
    ok, data = ext.uds.uds_read_memory_block(0x1000, 2048)
    assert ok is False
    ok, data = ext.uds.uds_read_memory_block(0x3000, 2048)
    assert ok and data == bus.flash[0x3000:0x3800]


def test_longer_answer_does_not_satisfy_a_short_read(rig):
    """The write path reads 16 bytes to prove a region is blank. Before, a
    2 KiB answer left over from an earlier request passed that check."""
    ext, bus, _flash_, _lines, _tmp = rig
    bus.kernel = True
    bus._reply(b"\x63" + (0x5000).to_bytes(4, "big") + bus.flash[0x5000:0x5800])  # late answer
    orig = bus._request
    bus._request = lambda req: None if req[:1] == b"\x23" else orig(req)  # real one never comes
    # stop the 20 ms pre-request drain from hiding the late answer
    ext.uds.drain_rx = lambda *_a, **_k: None
    ok, data = ext.uds.uds_read_memory_block(0x5000, 16)
    assert ok is False


# ---- leaving the ECU as it was found -----------------------------------
def test_lost_reset_does_not_leave_the_kernel_in_the_ecu(rig):
    """Before: the reset reply was not checked. If the request was lost the
    tool said 'saved' and the ECU stayed in the read kernel."""
    ext, bus, flash, _lines, _tmp = rig
    bus.ignore_resets = 1
    res = ext.full_read(None, verify_os=None)
    assert res.ok, res.error
    assert res.data == _expected(flash)
    assert bus.kernel is False, "read kernel left in the ECU"


def test_cancel_removes_the_kernel(rig):
    ext, bus, _flash_, _lines, tmp = rig
    hits = {"n": 0}

    def stop() -> bool:
        hits["n"] += 1
        return hits["n"] > 20

    ext._stop = stop
    res = ext.full_read(None, verify_os=None)
    assert res.ok is False and "cancel" in res.error.lower()
    assert bus.kernel is False, "read kernel left in the ECU"
    assert res.partial_path is not None and res.partial_path.stat().st_size < SPAN


# ---- saving ------------------------------------------------------------
def test_dump_is_kept_when_the_reads_folder_cannot_be_written(rig, monkeypatch, tmp_path):
    """Before: the ECU was reset, the save failed, and seven minutes of
    reading were thrown away with nothing on disk."""
    ext, _bus, flash, _lines, _tmp = rig
    blocker = tmp_path / "not_a_folder"
    blocker.write_text("x", encoding="utf-8")
    monkeypatch.setattr(ebx, "DEFAULT_OUTPUT_DIR", blocker / "reads")
    monkeypatch.setattr(ebx, "FALLBACK_OUTPUT_DIR", tmp_path / "fallback", raising=False)
    res = ext.full_read(None, verify_os=None)
    assert res.ok, res.error
    assert res.path is not None and res.path.read_bytes() == _expected(flash)
    assert (tmp_path / "fallback") in res.path.parents


def test_chosen_output_folder_is_used(rig, tmp_path):
    """Before: full_read(output_dir=...) made the folder and then saved to
    Documents anyway."""
    ext, _bus, _flash_, _lines, _tmp = rig
    ext.output_dir = tmp_path / "chosen"
    res = ext.full_read(None, verify_os=None)
    assert res.ok, res.error
    assert res.path.parent == tmp_path / "chosen"


def test_kernel_that_starts_late_is_not_left_in_the_ecu(rig):
    """Before: if the kernel missed the 3 s start check the tool reported
    'Kernel upload failed' and left it running in the ECU."""
    ext, bus, _flash_, _lines, _tmp = rig
    bus.slow_start_s = 4.5
    res = ext.full_read(None, verify_os=None)
    assert res.ok is False
    assert bus.kernel_uploads == 1
    assert bus.kernel is False, "read kernel left in the ECU"


@pytest.mark.parametrize("stray", ["late block", "kernel ack", "short block", "refusal"])
def test_one_stray_answer_costs_a_retry_not_the_read(rig, stray):
    """A stray answer in front of the right one must not end up in the dump,
    and one stray must not fail the read."""
    ext, bus, flash, _lines, _tmp = rig
    real, hits = bus._request, []

    def request(req: bytes) -> None:
        if bus.kernel and req[:5] == b"\x23\x00\x00\x40\x00" and not hits:
            hits.append(req)
            if stray == "late block":
                bus._reply(b"\x63\x00\x00\x38\x00" + bus._mem(0x3800, 0x800))
            elif stray == "kernel ack":
                bus._emit(b"\x07\x5A\xBB" + b"SCPB")
            elif stray == "short block":
                bus._reply(b"\x63\x00\x00\x40\x00" + bus._mem(0x4000, 0x7F0))
            else:
                bus._emit(bytes([0x03, 0x7F, 0x36, 0x24]))
        real(req)

    bus._request = request
    res = ext.full_read(None, verify_os=None)
    assert hits and res.ok, res.error
    assert res.data == _expected(flash)
    assert bus.kernel is False
