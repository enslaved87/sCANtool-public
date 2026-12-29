"""Write-path safety on a block-accurate fake. Never opens a CAN adapter.

The older fake bus erases a whole dest on $6B. The helper does not: it
erases one flash block (write_kernel/main.c select_bits). This fake erases
that block and nothing else, drops dead on a $6C that touches 0x1F000 and
on a $23 that touches an ECC hole, and needs a running helper to answer.

A fake bus is not an ECU. These tests show what the host code sends and
refuses. They prove nothing about metal.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from types import SimpleNamespace

import pytest

from scantool_public.features import e92_write as w
from scantool_public.features.c90fl_map import primary_fmc, select_bits
from scantool_public.paths import add_vendor_to_path

FLASH = w.FLASH_SIZE
CHUNK = w.CHUNK
VIN = "TESTSCANT00L00001"
OSID = "12664769"
ECU_ID = 0x7E8
FF = b"\xff"


def kernel_span(addr: int) -> tuple[int, int]:
    """Block the helper erases for $6B addr, from the kernel's select table."""
    if w.SHADOW_BASE <= addr < w.SHADOW_BASE + w.SHADOW_SIZE:
        return w.SHADOW_BASE, w.SHADOW_SIZE

    def key(a: int):
        return ("has" if a >= 0x100000 else primary_fmc(a), select_bits(a))

    want = key(addr)
    lo = addr & ~0xFFF
    while lo - 0x1000 >= 0 and key(lo - 0x1000) == want:
        lo -= 0x1000
    hi = (addr & ~0xFFF) + 0x1000
    while hi < FLASH and key(hi) == want:
        hi += 0x1000
    return lo, hi - lo


def make_image(seed: int = 1) -> bytearray:
    """4 MiB with no 0x00, no 0xFF and no blank tail anywhere."""
    base = bytes(((j * (2 * seed + 1) + seed) % 250) + 3 for j in range(CHUNK))
    out = bytearray()
    for k in range(FLASH // CHUNK):
        r = (k * 37 + seed) % CHUNK
        out += base[r:] + base[:r]
    out[w.VIN_ADDR : w.VIN_ADDR + 17] = VIN.encode("ascii")
    out[0xC0110:0xC0118] = OSID.encode("ascii")
    out[w.MAS_55AA_OFF : w.MAS_55AA_OFF + 2] = w.MAS_55AA
    return out


def spare_module(seed: int = 2) -> bytearray:
    """A module with other contents whose VIN page past 0x13FFF is blank."""
    nor = make_image(seed)
    nor[0x14000:0x20000] = FF * 0xC000
    return nor


class World:
    def __init__(self, nor: bytes, family: str = "early"):
        self.nor = bytearray(nor)
        self.shadow = bytearray(b"\x5a" * w.SHADOW_SIZE)
        self.family = family
        self.vin = VIN
        self.osid = OSID
        self.alive = False
        self.uploads = 0
        self.battery: float | None = 12.6
        self.fail_reads_after_programs: int | None = None
        self.reads: list[tuple[int, int]] = []


class BlockBus:
    """SCPB-W1 as the host sees it: $6B one block, $6C 4 KiB AND, $11 reset."""

    def __init__(self, world: World):
        self.world = world
        self.rx: list[bytes] = []
        self.erases: list[int] = []
        self.programs: list[int] = []
        self.resets = 0
        self.frames = 0
        self.fail_erase: set[int] = set()
        self.fail_program: dict[int, int] = {}
        self.corrupt_program = False
        self.sha = hashlib.sha256()
        self._fill: tuple[int, bytearray] | None = None

    def _mem(self, addr: int) -> tuple[bytearray, int]:
        if addr >= w.SHADOW_BASE:
            return self.world.shadow, addr - w.SHADOW_BASE
        return self.world.nor, addr

    def send(self, msg, timeout=None) -> None:
        del timeout
        data = bytes(msg.data)[:8].ljust(8, b"\x00")
        self.frames += 1
        self.sha.update(data)
        if not self.world.alive:
            return
        if self._fill is not None:
            addr, buf = self._fill
            buf += data
            if len(buf) >= CHUNK:
                self._fill = None
                self._program(addr, bytes(buf[:CHUNK]))
            return
        n = data[0] & 0x0F
        payload = data[1 : 1 + n]
        if not payload:
            return
        if payload[0] == 0x6B and len(payload) >= 5:
            addr = int.from_bytes(payload[1:5], "big")
            if addr in self.fail_erase:
                return
            base, size = kernel_span(addr)
            mem, off = self._mem(base)
            mem[off : off + size] = FF * size
            self.erases.append(addr)
            self.rx.append(addr.to_bytes(4, "big") + b"SCPB")
        elif payload[0] == 0x6C and len(payload) >= 5:
            self._fill = (int.from_bytes(payload[1:5], "big"), bytearray())
        elif payload[0] == 0x11:
            self.resets += 1
            self.world.alive = False

    def _program(self, addr: int, chunk: bytes) -> None:
        if addr < 0x20000 and addr + CHUNK > 0x1F000:
            self.world.alive = False  # metal: $6C 0x1F000 never answers
            return
        mem, off = self._mem(addr)
        left = self.fail_program.get(addr, 0)
        n = CHUNK // 2 if left else CHUNK
        for i in range(n):
            b = chunk[i] & 0xF0 if self.corrupt_program else chunk[i]
            mem[off + i] &= b
        self.programs.append(addr)
        if left:
            self.fail_program[addr] = left - 1
            self.rx.append(b"ERR\x02" + bytes(4))
            return
        self.rx.append(addr.to_bytes(4, "big") + b"SCPB")

    def recv(self, timeout=None):
        del timeout
        if not self.rx:
            return None
        return SimpleNamespace(data=self.rx.pop(0), arbitration_id=ECU_ID, is_error_frame=False)

    def shutdown(self) -> None:
        return


class BlockExt:
    """Stands in for the vendor extractor. Family comes from the 'seed'."""

    def __init__(self, bus, log=None, detail_log=None, variant=None, stop_check=None, kernel_path=None):
        del log, detail_log, stop_check, kernel_path
        self.bus = bus
        self.world = bus.world
        self.variant = variant
        self._cached_vin = ""
        self.uds = SimpleNamespace(
            stack=SimpleNamespace(reset=lambda: None),
            drain_rx=lambda _t: None,
            uds_read_memory_block=self._read,
        )

    def is_kernel_alive(self, _timeout=0.5) -> bool:
        return bool(self.world.alive)

    def probe_identity(self):
        return self.world.vin, self.world.osid

    def read_battery_voltage_v(self):
        return self.world.battery

    def upload_kernel(self, require_early=False) -> bool:
        del require_early
        self.world.uploads += 1
        self.world.alive = True
        self.variant = SimpleNamespace(name=self.world.family.upper())
        return True

    def recover_to_stock(self) -> None:
        self.world.alive = False

    def _read(self, addr, n, timeout_s=15.0):
        del timeout_s
        wd = self.world
        limit = wd.fail_reads_after_programs
        if not wd.alive or (limit is not None and len(self.bus.programs) >= limit):
            return False, b""
        for lo, cnt in w.ECC_HOLES:
            if addr < lo + cnt and lo < addr + n:
                wd.alive = False  # machine check: the helper is gone
                return False, b""
        wd.reads.append((addr, n))
        if addr >= w.SHADOW_BASE:
            off = addr - w.SHADOW_BASE
            return True, bytes(wd.shadow[off : off + n])
        if addr < 0 or addr + n > FLASH:
            return False, b""
        return True, bytes(wd.nor[addr : addr + n])


@pytest.fixture
def rig(monkeypatch):
    add_vendor_to_path()
    import ecu_bin_extractor

    monkeypatch.setattr(ecu_bin_extractor, "E92BinExtractor", BlockExt)
    monkeypatch.setattr(w.time, "sleep", lambda *_a, **_k: None)
    real_wait = w._wait_ack
    monkeypatch.setattr(
        w, "_wait_ack", lambda bus, addr, timeout_s, log: real_wait(bus, addr, min(timeout_s, 0.15), log)
    )

    w._BOOT_UNPROVEN.clear()

    def make(nor: bytes, family: str = "early"):
        world = World(nor, family)
        return world, BlockBus(world)

    return make


def _clone(image, bus, dest, **kw):
    kw.setdefault("variant", "early")
    kw.setdefault("allow_image_mismatch", True)
    return w.execute_write(image=bytes(image), dest=dest, bus=bus, clone=True, **kw)


# ---------------------------------------------------------------- geometry


def test_erase_span_matches_the_kernel_select_table():
    for addr in range(0, FLASH, 0x1000):
        assert w.erase_span(addr) == kernel_span(addr), hex(addr)
    assert w.erase_span(w.SHADOW_BASE) == (w.SHADOW_BASE, w.SHADOW_SIZE)


def test_only_the_60k_vin_dest_is_longer_than_its_erased_block():
    longer = [
        d.name
        for d in w.PROVEN_DESTS + w.LATE_CLONE_LOW + (w.VIN_DEST, w.SHADOW_DEST)
        if d.size > kernel_span(d.addr)[1] or kernel_span(d.addr)[0] != d.addr
    ]
    assert longer == [w.VIN_DEST.name]


def test_shipped_helper_is_the_pinned_build(rig, monkeypatch, tmp_path):
    assert w.write_kernel_is_shipped_build()
    other = tmp_path / "write_kernel.bin"
    other.write_bytes(b"\x60\x00\x00\x00" * 64)
    monkeypatch.setattr(w, "WRITE_KERNEL", other)
    image = make_image(1)
    world, bus = rig(make_image(2))
    with pytest.raises(w.WriteBlocked) as ctx:
        w.execute_write(image=bytes(image), dest=0x40000, bus=bus, variant="early")
    assert "shipped build" in str(ctx.value)
    assert world.uploads == 0 and bus.frames == 0


# ------------------------------------------------- dest table cannot be bypassed


@pytest.mark.parametrize(
    "made_up",
    [
        w.Dest(0x1F000, 0x1000, "0x1F000"),
        w.Dest(0x0, 0x4000, "Boot 0x0"),
        w.Dest(0x40000, 0x40000, "wide LAS"),
        w.Dest(0x100000, 0x80000, "HAS as single module", False),
    ],
)
def test_a_dest_object_cannot_bypass_the_dest_list(rig, made_up):
    image = make_image(1)
    world, bus = rig(make_image(2))
    before = bytes(world.nor)
    with pytest.raises(w.WriteBlocked):
        w.execute_write(image=bytes(image), dest=made_up, bus=bus, variant="early")
    assert bus.erases == [] and bus.programs == []
    assert bytes(world.nor) == before


def test_plan_write_checks_a_dest_object_too():
    image = bytes(make_image(1))
    with pytest.raises(w.WriteBlocked):
        w.plan_write(image, dest=w.Dest(0x1F000, 0x1000, "x"), variant="early")
    with pytest.raises(w.WriteBlocked):
        w.plan_write(image, dest=w.Dest(0x0, 0x10000, "boot"), variant="early", clone=True)
    ok = w.plan_write(image, dest=w.Dest(0x40000, 0x20000, "any name"), variant="early")
    assert ok.dests[0].name == "LAS 0x40000"


def test_helper_commands_refuse_0x1f000_when_called_directly(rig):
    world, bus = rig(make_image(2))
    world.alive = True
    before = bytes(world.nor)
    log = lambda _m: None  # noqa: E731
    with pytest.raises(w.WriteBlocked):
        w.program_4k(bus, 0x1F000, b"\x11" * CHUNK, log)
    with pytest.raises(w.WriteBlocked):
        w.program_4k(bus, 0x40800, b"\x11" * CHUNK, log)
    with pytest.raises(w.WriteBlocked):
        w.erase_dest(bus, 0x1F000, log)
    with pytest.raises(w.WriteBlocked):
        w.erase_dest(bus, 0x44000, log)
    with pytest.raises(w.WriteBlocked):
        w.program_payload(bus, w.Dest(0x1E000, 0x2000, "x"), b"\x11" * 0x2000, log)
    assert bus.frames == 0 and world.alive
    assert bytes(world.nor) == before


# ------------------------------------------------------- family and switches


def test_late_dest_list_is_refused_on_a_module_that_answers_early(rig):
    """The GUI picks the list from the VIN model year. The seed decides."""
    image = make_image(1)
    world, bus = rig(make_image(2), family="early")
    before = bytes(world.nor)
    for dest in (0x40000, 0x20000, 0x0):
        world.alive = False
        with pytest.raises(w.WriteBlocked) as ctx:
            _clone(image, bus, dest, late=True)
        assert "LATE" in str(ctx.value)
    assert bus.erases == [] and bus.programs == []
    assert bytes(world.nor) == before


def test_late_dest_on_a_resident_helper_needs_an_established_family(rig):
    image = make_image(1)
    world, bus = rig(make_image(2), family="late")
    world.alive = True  # helper left over; this bus never saw the upload
    with pytest.raises(w.WriteBlocked) as ctx:
        _clone(image, bus, 0x0, late=True, reuse_kernel=True)
    assert "not established" in str(ctx.value)
    assert bus.erases == []


def test_late_clone_boot_tile_still_writes_on_a_late_module(rig):
    image = make_image(1)
    world, bus = rig(make_image(2), family="late")
    out = _clone(image, bus, 0x0, late=True)
    assert out.ok
    assert bus.erases == [0x0]
    assert world.nor[0:0x4000] == image[0:0x4000]
    assert world.nor[0x4000:0x10000] == make_image(2)[0x4000:0x10000]
    assert bus.resets == 1


def test_go_switches_mean_the_module_not_the_callers_word(rig, monkeypatch):
    monkeypatch.setattr(w, "EARLY_WRITE_GO", False)
    image = make_image(1)
    world, bus = rig(make_image(2), family="early")
    with pytest.raises(w.WriteBlocked) as ctx:
        w.execute_write(image=bytes(image), dest=0x40000, bus=bus, variant="late")
    assert "EARLY write is not enabled" in str(ctx.value)
    assert bus.erases == []


def test_low_battery_refuses_before_the_helper_is_uploaded(rig):
    image = make_image(1)
    world, bus = rig(make_image(2))
    world.battery = 10.4
    with pytest.raises(w.WriteBlocked) as ctx:
        w.execute_write(image=bytes(image), dest=0x40000, bus=bus, variant="early")
    assert "10.4" in str(ctx.value)
    assert world.uploads == 0 and bus.frames == 0


def test_key_on_battery_under_12_writes_with_a_warning(rig):
    """v1.0.12 wrote here. Key on, engine off, a good battery can read 11.8 V."""
    image = make_image(1)
    world, bus = rig(make_image(2))
    world.battery = 11.8
    lines = []
    out = w.execute_write(image=bytes(image), dest=0x40000, bus=bus, variant="early", log=lines.append)
    assert out.ok and world.nor[0x40000:0x60000] == image[0x40000:0x60000]
    assert any("11.8 V is low" in ln for ln in lines)


@pytest.mark.parametrize("reading", [None, 0.0, 12.0, 13.9])
def test_no_reading_or_a_good_reading_does_not_refuse(rig, reading):
    image = make_image(1)
    world, bus = rig(make_image(2))
    world.battery = reading
    out = w.execute_write(image=bytes(image), dest=0x40000, bus=bus, variant="early")
    assert out.ok and world.nor[0x40000:0x60000] == image[0x40000:0x60000]


# ------------------------------------------------ the 60 KiB VIN dest (EARLY clone)


def test_vin_dest_is_refused_when_pages_past_the_erased_block_hold_other_data(rig):
    """$6B 0x10000 erases 16 KiB. The other 44 KiB would be programmed over."""
    image = make_image(1)
    world, bus = rig(make_image(2), family="early")
    before = bytes(world.nor)
    with pytest.raises(w.WriteBlocked) as ctx:
        _clone(image, bus, 0x10000)
    assert "without an erase" in str(ctx.value)
    assert bus.erases == [] and bus.programs == []
    assert bytes(world.nor) == before


def test_clone_is_refused_at_its_first_dest_when_the_vin_dest_would_be(rig):
    """Not after ten dests are written and have to be rolled back."""
    image = make_image(1)
    world, bus = rig(make_image(2), family="early")
    before = bytes(world.nor)
    with pytest.raises(w.WriteBlocked) as ctx:
        _clone(image, bus, 0x40000)
    assert "VIN 0x10000" in str(ctx.value) and "without an erase" in str(ctx.value)
    assert bus.erases == [] and bytes(world.nor) == before


def test_skip_tail_clone_is_refused_at_its_first_dest(rig, tmp_path, monkeypatch):
    monkeypatch.setattr(w, "READS_DIR", tmp_path / "r")
    monkeypatch.setattr(w, "WRITES_DIR", tmp_path / "w")
    image = _skip_tail_image(1)
    world, bus = rig(spare_module(), family="early")
    with pytest.raises(w.WriteBlocked) as ctx:
        _clone(image, bus, 0x40000)
    assert "old skip-tail read" in str(ctx.value)
    assert bus.erases == []


def test_vin_dest_still_writes_when_the_rest_of_the_page_is_blank(rig):
    image = make_image(1)
    nor = make_image(2)
    nor[0x14000:0x20000] = FF * 0xC000
    tail = bytes(range(3, 9)) * 2
    nor[0x1FFF0 - 12 : 0x1FFF0] = tail  # a few live bytes in the 4 KiB nobody writes
    world, bus = rig(nor, family="early")
    out = _clone(image, bus, 0x10000)
    assert out.ok
    assert bus.erases == [0x10000]
    assert world.nor[0x10000:0x1F000] == image[0x10000:0x1F000]
    assert world.nor[0x1F000:0x20000] == nor[0x1F000:0x20000]
    assert all(a < 0x1F000 for a in bus.programs)


def test_vin_dest_accepts_pages_that_already_equal_the_image(rig):
    image = make_image(1)
    nor = make_image(2)
    nor[0x14000:0x1F000] = image[0x14000:0x1F000]
    world, bus = rig(nor, family="early")
    assert _clone(image, bus, 0x10000).ok
    assert world.nor[0x10000:0x1F000] == image[0x10000:0x1F000]


# -------------------------------------------------------------- blank tails


def _blank_tail(buf: bytearray, tail: int) -> None:
    buf[tail : tail + w.SKIP_TAIL_SIZE] = FF * w.SKIP_TAIL_SIZE


def test_a_complete_image_is_written_as_it_is_blank_tails_included(rig):
    """8 to 16 tails of a real complete read are blank on the chip."""
    image = make_image(1)
    _blank_tail(image, 0xCF800)
    world, bus = rig(make_image(2), family="early")
    out = w.execute_write(
        image=bytes(image), dest=0xC0000, bus=bus, variant="early", allow_image_mismatch=True
    )
    assert out.ok
    assert world.nor[0xC0000:0x100000] == image[0xC0000:0x100000]


def test_a_complete_image_cloned_is_written_as_it_is(rig):
    image = make_image(1)
    _blank_tail(image, 0xCF800)
    world, bus = rig(spare_module(), family="early")
    assert _clone(image, bus, 0xC0000).ok
    assert world.nor[0xC0000:0x100000] == image[0xC0000:0x100000]


def _skip_tail_image(seed: int = 1) -> bytearray:
    image = make_image(seed)
    for tail in w.skip_tail_windows(0x10000, FLASH):
        _blank_tail(image, tail)
    return image


def test_skip_tail_image_is_refused_for_calibration_and_entire(rig):
    world, bus = rig(make_image(2))
    with pytest.raises(w.WriteBlocked) as ctx:
        w.execute_write(image=bytes(_skip_tail_image()), dest=0x40000, bus=bus, variant="early")
    assert "skip-tail" in str(ctx.value).lower()
    assert world.uploads == 0 and bus.frames == 0


def test_skip_tail_clone_onto_other_contents_is_refused_before_erase(rig, tmp_path, monkeypatch):
    """The module's own 2 KiB belongs to a different build. It is not used."""
    monkeypatch.setattr(w, "READS_DIR", tmp_path / "r")
    monkeypatch.setattr(w, "WRITES_DIR", tmp_path / "w")
    image = _skip_tail_image(1)
    world, bus = rig(spare_module(), family="early")
    before = bytes(world.nor)
    with pytest.raises(w.WriteBlocked) as ctx:
        _clone(image, bus, 0xC0000)
    assert "old skip-tail read" in str(ctx.value)
    assert "Nothing was erased" in str(ctx.value)
    assert bus.erases == [] and bus.programs == []
    assert bytes(world.nor) == before


def test_skip_tail_clone_onto_the_same_build_keeps_the_live_tails(rig, tmp_path, monkeypatch):
    monkeypatch.setattr(w, "READS_DIR", tmp_path / "r")
    monkeypatch.setattr(w, "WRITES_DIR", tmp_path / "w")
    full = make_image(1)
    image = _skip_tail_image(1)
    world, bus = rig(full, family="early")
    assert _clone(image, bus, 0xC0000).ok
    assert world.nor[0xC0000:0x100000] == full[0xC0000:0x100000]


def test_skip_tail_clone_uses_a_same_os_overlay_when_the_module_differs(rig, tmp_path, monkeypatch):
    monkeypatch.setattr(w, "READS_DIR", tmp_path / "r")
    monkeypatch.setattr(w, "WRITES_DIR", tmp_path / "w")
    full = make_image(1)
    image = _skip_tail_image(1)
    img_path = tmp_path / "dump.bin"
    img_path.write_bytes(bytes(image))
    (tmp_path / f"{OSID}_SKIP_TAILS.bin").write_bytes(bytes(full))
    world, bus = rig(spare_module(), family="early")
    out = w.execute_write(
        image=bytes(image), path=img_path, dest=0xC0000, bus=bus, variant="early",
        clone=True, allow_image_mismatch=True,
    )
    assert out.ok
    assert world.nor[0xC0000:0x100000] == full[0xC0000:0x100000]


def _run_splice(image, module, dest, overlay=None, same=False):
    lo, hi = dest.addr, dest.addr + dest.size
    return w.splice_skip_tails(
        bytes(image[lo:hi]), dest, bytes(module[lo:hi]), lambda _m: None,
        overlay=overlay, image=bytes(image), module_same=same,
    )


def _all_tails_blank(full) -> bytearray:
    out = bytearray(full)
    for tail in range(0xF800, FLASH, 0x10000):
        _blank_tail(out, tail)
    return out


@pytest.mark.parametrize("addr", [0xC000, 0x20000, 0xC0000])
def test_overlay_fills_tails_that_are_blank_on_a_module_of_the_same_build(addr):
    """2026-12-28 (review): the repair the v1.0.11 notes list. The module holds
    an earlier skip-tail clone of this build, so its own tails are blank."""
    full = make_image(1)
    skip = _all_tails_blank(full)
    dest = w.known_dest(addr)
    assert _run_splice(skip, skip, dest, bytes(full), same=True) == full[addr : addr + dest.size]


@pytest.mark.parametrize("addr,blank_from", [(0x80000, 0xB0000), (0x380000, 0x380000)])
def test_data_tail_after_a_blank_window_is_not_lost(addr, blank_from):
    """2026-12-28 (review): real images hold data at 0xBF800 and 0x3FF800
    behind blank flash. Same build: kept. Not shown to be: refused."""
    full = make_image(1)
    dest = w.known_dest(addr)
    end = addr + dest.size
    full[blank_from : end - 0x800] = FF * (end - 0x800 - blank_from)
    skip = _all_tails_blank(full)
    assert _run_splice(skip, full, dest, same=True) == full[addr:end]
    with pytest.raises(w.WriteBlocked):
        _run_splice(skip, full, dest, same=False)
    assert _run_splice(skip, full, dest, bytes(full), same=False) == full[addr:end]


def test_equal_bytes_before_a_tail_do_not_make_it_the_same_build(rig, tmp_path, monkeypatch):
    """2026-12-28 (review): two boot versions share 0xC000-0xF7FF and differ
    in the tail. The module's tail must not be used for the other boot."""
    monkeypatch.setattr(w, "READS_DIR", tmp_path / "r")
    monkeypatch.setattr(w, "WRITES_DIR", tmp_path / "w")
    full = make_image(1)
    skip = _all_tails_blank(full)
    module = bytearray(full)
    module[0x100:0x200] = make_image(2)[0x100:0x200]
    module[0xF800:0xF900] = make_image(2)[0xF800:0xF900]
    world, bus = rig(module, family="late")
    with pytest.raises(w.WriteBlocked) as ctx:
        _clone(skip, bus, 0xC000, late=True)
    assert "Nothing was erased" in str(ctx.value)
    assert bus.erases == [] and world.nor == module


def test_boot_tail_is_not_taken_from_an_overlay_with_another_boot():
    """2026-12-28 (review): the same OS can sit on another boot version."""
    good = make_image(1)
    skip = _all_tails_blank(good)
    module = make_image(2)
    dest = w.known_dest(0xC000)
    other = bytearray(good)
    other[0x100] ^= 0x01
    with pytest.raises(w.WriteBlocked):
        _run_splice(skip, module, dest, bytes(other))
    assert _run_splice(skip, module, dest, bytes(good)) == good[0xC000:0x10000]


def test_overlay_added_while_the_program_is_open_is_found(tmp_path, monkeypatch):
    monkeypatch.setattr(w, "READS_DIR", tmp_path / "r")
    monkeypatch.setattr(w, "WRITES_DIR", tmp_path / "w")
    w._OVERLAY_MEMO.clear()
    image = bytes(make_image(1))
    img_path = tmp_path / "dump.bin"
    img_path.write_bytes(image)
    assert w.find_skip_tail_overlay(image, img_path) is None
    (tmp_path / f"{OSID}_SKIP_TAILS.bin").write_bytes(image)
    assert w.find_skip_tail_overlay(image, img_path) == image


# ----------------------------------------------------------------- ECC holes


def test_ecc_hole_bytes_are_never_programmed(rig):
    image = make_image(1)
    image[0x2FFF8:0x30000] = bytes(8)
    world, bus = rig(make_image(2), family="late")
    assert _clone(image, bus, 0x20000, late=True).ok
    assert world.nor[0x20000:0x2FFF8] == image[0x20000:0x2FFF8]
    assert world.nor[0x2FFF8:0x30000] == FF * 8
    assert world.alive is False and bus.resets == 1  # reset, not a dead helper


# ------------------------------------------------------------- fault handling


def test_verify_read_error_on_a_large_dest_does_not_erase_it_again(rig):
    image = make_image(1)
    world, bus = rig(make_image(2), family="early")
    world.fail_reads_after_programs = 0x40000 // CHUNK
    with pytest.raises(w.WriteBlocked) as ctx:
        w.execute_write(
            image=bytes(image), dest=0x80000, bus=bus, variant="early", allow_image_mismatch=True
        )
    assert "verify incomplete" in str(ctx.value)
    assert bus.erases == [0x80000]
    assert world.nor[0x80000:0xC0000] == image[0x80000:0xC0000]


def test_no_reset_is_sent_while_a_boot_tile_is_erased_and_not_put_back(rig):
    image = make_image(1)
    world, bus = rig(make_image(2), family="late")
    bus.fail_program = {0x0: 99}
    with pytest.raises(w.WriteBlocked) as ctx:
        _clone(image, bus, 0x0, late=True)
    assert world.nor[0:0x4000] != make_image(2)[0:0x4000]  # tile is not the old boot
    assert bus.resets == 0
    assert world.alive is True
    assert "Do NOT power off" in str(ctx.value)


def test_the_next_job_does_not_reset_a_module_with_an_erased_boot_tile(rig):
    """2026-12-28 (review): the GUI opens a new bus for the next job. The
    refusal "a kernel is already in SRAM" used to end in a reset."""
    image = make_image(1)
    world, bus = rig(make_image(2), family="late")
    bus.fail_program = {0x0: 99, 0x4000: 99}
    done = [(w.known_dest(0x4000), bytes(make_image(2)[0x4000:0x8000]))]
    with pytest.raises(w.WriteBlocked) as ctx:
        _clone(image, bus, 0x0, late=True, rollback=done)
    assert "Do NOT power off" in str(ctx.value)
    assert "ower-cycle" not in str(ctx.value)
    assert "ower-cycle" not in w._rollback_note(0, 1, True)
    for forget in (False, True):  # True: the program was restarted in between
        if forget:
            w._BOOT_UNPROVEN.clear()
        nxt = BlockBus(world)
        with pytest.raises(w.WriteBlocked) as ctx:
            _clone(image, nxt, 0x40000, late=True)
        assert "do not power off" in str(ctx.value).lower()
        assert nxt.resets == 0 and nxt.erases == [] and world.alive


def test_one_lost_verify_read_is_read_again(rig, monkeypatch):
    image = make_image(1)
    real = BlockExt._read
    for addr, kw in ((0x4000, {"clone": True, "late": True}), (0x40000, {}), (0x80000, {})):
        world, bus = rig(make_image(2), family="late")
        dest = w.known_dest(addr)
        lost = []

        def once(self, a, n, timeout_s=15.0, bus=bus, dest=dest, lost=lost):
            if len(bus.programs) >= dest.size // CHUNK and not lost:
                lost.append(a)
                return False, b""
            return real(self, a, n, timeout_s)

        monkeypatch.setattr(BlockExt, "_read", once)
        out = w.execute_write(
            image=bytes(image), dest=addr, bus=bus, variant="early", allow_image_mismatch=True, **kw
        )
        assert out.ok and lost and bus.erases == [addr] and bus.resets == 1


def test_boot_tile_fault_that_restores_cleanly_still_resets(rig):
    image = make_image(1)
    old = make_image(2)
    world, bus = rig(old, family="late")
    bus.fail_program = {0x1000: 1}
    with pytest.raises(w.WriteBlocked) as ctx:
        _clone(image, bus, 0x0, late=True)
    assert world.nor[0:0x4000] == old[0:0x4000]
    assert bus.resets == 1
    assert "power off" not in str(ctx.value)


def test_restore_is_read_back_before_it_is_called_restored(rig):
    old = make_image(2)
    world, bus = rig(old, family="late")
    world.alive = True
    dest = w.dest_by_addr(0x40000)
    world.nor[0x40000:0x60000] = make_image(1)[0x40000:0x60000]
    bus.corrupt_program = True
    with pytest.raises(w.WriteBlocked) as ctx:
        w.restore_preread(
            bus, dest, bytes(old[0x40000:0x60000]), "erase_then_program", BlockExt(bus), lambda _m: None
        )
    assert "did not read back" in str(ctx.value)


def test_rollback_finds_a_clone_dest_given_as_an_address(rig):
    old = make_image(2)
    world, bus = rig(old, family="late")
    world.alive = True
    world.nor[0x14000:0x18000] = make_image(1)[0x14000:0x18000]
    done, skipped = w.rollback_committed_dests(
        bus, [(0x14000, bytes(old[0x14000:0x18000]))], BlockExt(bus), lambda _m: None
    )
    assert (done, skipped) == (1, 0)
    assert world.nor[0x14000:0x18000] == old[0x14000:0x18000]


def test_rollback_refuses_a_made_up_dest(rig):
    old = make_image(2)
    world, bus = rig(old, family="late")
    world.alive = True
    done, skipped = w.rollback_committed_dests(
        bus, [(w.Dest(0x1C000, 0x4000, "x"), bytes(old[0x1C000:0x20000]))], BlockExt(bus), lambda _m: None
    )
    assert (done, skipped) == (0, 1)
    assert bus.erases == [] and bytes(world.nor) == bytes(old)


# -------------------------------------------------------------------- shadow


def test_shadow_dump_is_not_picked_from_a_folder_with_two_different_ones(tmp_path):
    img = tmp_path / "E92_12709263_FULLREAD_261014-155605.bin"
    img.write_bytes(b"\x00" * 16)
    a = bytes([0x5A]) * w.SHADOW_SIZE
    b = bytes([0xA5]) * w.SHADOW_SIZE
    (tmp_path / "E92_12696753_SHADOW_261001-101010.bin").write_bytes(a)
    assert w.find_clone_shadow(img) == a
    (tmp_path / "E92_12709263_SHADOW_261014-160000.bin").write_bytes(b)
    assert w.find_clone_shadow(img) is None
    paired = tmp_path / (img.stem + "_SHADOW.bin")
    paired.write_bytes(b)
    assert w.find_clone_shadow(img) == b


def test_blank_password_shadow_dump_is_not_programmed():
    image = bytes(make_image(1))
    good = bytearray(b"\x5a" * w.SHADOW_SIZE)
    plan = w.plan_write(image, dest=w.SHADOW_BASE, variant="late", clone=True, shadow=bytes(good))
    assert plan.dests[0].addr == w.SHADOW_BASE
    for bad in (FF * w.SHADOW_SIZE, bytes(w.SHADOW_SIZE)):
        with pytest.raises(w.WriteBlocked):
            w.plan_write(image, dest=w.SHADOW_BASE, variant="late", clone=True, shadow=bad)
    blank_pwd = bytearray(good)
    blank_pwd[0x3DD8:0x3DE0] = FF * 8
    with pytest.raises(w.WriteBlocked):
        w.plan_write(image, dest=w.SHADOW_BASE, variant="late", clone=True, shadow=bytes(blank_pwd))


# ---------------------------------------------- EARLY bench switch (Part B)

# Recorded by running early_clone_transcript() and early_clone_text() against
# the unchanged v1.0.12 tree with this same fake (see REPORT.md for the command).
GOLDEN = {
    "frames": "65314958f93dd19513b7e64ff9100fc1e63095b5db1c80ff197a14c628ab7f1f",
    "flash": "ffcd9c44793c04d89797ce27c6f3bd54f6aa690cffe2244bd259483e24987bad",
    "counts": "([262144, 524288, 1048576, 65536], 1, 1, 239, 122612)",
    "reads": "636a1e4d2df335887f1ebadf53a9652d054a014b4ddb2dbbcaa73a59f6007a20",
}
GOLDEN_TEXT = "1e1bb89b575bfd4a3b526024a0decfe1e917304658dc4bf091a11b66b7e8bf9d"

GOLDEN_DESTS = (0x40000, 0x80000, 0x100000, 0x10000)
# The one bus exchange this pass adds to a healthy EARLY clone: the VIN page
# past the erased block is read once before the first erase of the job.
PREFLIGHT_READS = [(0x14000 + k * 2048, 2048) for k in range(22)]


def early_clone_transcript(mod) -> dict:
    """Every frame, every read and the final flash of a healthy EARLY clone."""
    image = make_image(1)
    world = World(spare_module(), "early")
    bus = BlockBus(world)
    committed: list = []
    for i, addr in enumerate(GOLDEN_DESTS):
        out = mod.execute_write(
            image=bytes(image),
            dest=addr,
            bus=bus,
            variant="early",
            reuse_kernel=(i > 0),
            reset=(i + 1 == len(GOLDEN_DESTS)),
            allow_image_mismatch=True,
            rollback=committed,
            clone=True,
            late=False,
            shadow=b"",
        )
        assert out.ok
        committed.append((out.dest or addr, out.preread))
    return {
        "frames": bus.sha.hexdigest(),
        "flash": hashlib.sha256(bytes(world.nor)).hexdigest(),
        "counts": repr((bus.erases, bus.resets, world.uploads, len(bus.programs), bus.frames)),
        "reads": list(world.reads),
    }


def reads_digest(reads: list) -> str:
    return hashlib.sha256(repr(list(reads)).encode()).hexdigest()


OLD_TAIL_TEXT = "R2 skip-tails come from live NOR, then {OSID}_SKIP_TAILS.bin if live is FF."


def early_clone_text(mod) -> str:
    """Dest list and every user-facing clone string for an EARLY module.

    Two sentences changed on purpose in the safety pass (blank-tail rule,
    VIN page rule). They are mapped back here, so the digest shows that
    nothing else moved.
    """
    new_tail = getattr(mod, "SKIP_TAIL_SCOPE_TEXT", OLD_TAIL_TEXT)
    new_need = getattr(mod, "EARLY_VIN_PAGE_NEED_TEXT", None)
    image = bytes(make_image(1))
    info = mod.describe_image(image)
    scope = dict(mod.clone_scope(late=False))
    scope["summary"] = scope["summary"].replace(new_tail, OLD_TAIL_TEXT)
    scope["need"] = tuple(x for x in scope["need"] if x != new_need)
    confirm = mod.clone_confirm_text(minutes=(3, 9), late=False).replace(new_tail, OLD_TAIL_TEXT)
    if new_need:
        confirm = confirm.replace(f"  • {new_need}\n", "")
    parts = [
        repr(mod.clone_dests(late=False)),
        repr(mod.clone_dests(late=False, shadow=True)),
        repr(sorted(scope.items())),
        confirm,
        repr(sorted(info.items())),
        repr([mod.dest_by_addr(a, clone=True, late=False) for a in (0x40000, 0x10000, 0x380000)]),
    ]
    return hashlib.sha256("\n".join(parts).encode()).hexdigest()


def test_switch_is_off_and_nothing_else_can_turn_it_on():
    assert w.EARLY_FULL_CLONE_GO is False
    root = Path(w.__file__).resolve().parents[1]
    hits = []
    for py in sorted(root.rglob("*.py")):
        for n, line in enumerate(py.read_text(encoding="utf-8").splitlines(), 1):
            if "EARLY_FULL_CLONE_GO" in line:
                hits.append((py.name, n, line.strip()))
    assert {name for name, _n, _l in hits} == {"e92_write.py"}
    assigns = [line for _f, _n, line in hits if line.replace(" ", "").startswith("EARLY_FULL_CLONE_GO=")]
    assert assigns == ["EARLY_FULL_CLONE_GO = False"]


def test_switch_off_early_clone_list_and_text_are_what_they_were():
    assert w.clone_dests(late=False) == tuple(w.entire_dests()) + (w.VIN_DEST,)
    assert early_clone_text(w) == GOLDEN_TEXT
    scope = w.clone_scope(late=False)
    assert w.SKIP_TAIL_SCOPE_TEXT in scope["summary"]
    assert w.EARLY_VIN_PAGE_NEED_TEXT in scope["need"]
    assert OLD_TAIL_TEXT not in w.clone_confirm_text(late=False)
    assert OLD_TAIL_TEXT not in w.clone_confirm_text(late=True)


def test_switch_off_early_clone_sends_what_it_sent_before(rig):
    """Same frames to the helper, same flash, same reads plus the preflight."""
    got = early_clone_transcript(w)
    assert got["frames"] == GOLDEN["frames"]
    assert got["flash"] == GOLDEN["flash"]
    assert got["counts"] == GOLDEN["counts"]
    n = len(PREFLIGHT_READS)
    assert got["reads"][:n] == PREFLIGHT_READS
    assert reads_digest(got["reads"][n:]) == GOLDEN["reads"]


def _bench_nor(image: bytes) -> bytearray:
    nor = make_image(2)
    nor[0:w.BOOT_END] = image[0:w.BOOT_END]
    return nor


def test_switch_on_early_list_has_tiles_and_no_boot_no_shadow(monkeypatch):
    monkeypatch.setattr(w, "EARLY_FULL_CLONE_GO", True)
    dests = w.clone_dests(late=False, shadow=True)
    low = [d for d in dests if d.addr < 0x40000]
    assert [(d.addr, d.size) for d in low] == [
        (0x1C000, 0x3000), (0x20000, 0x10000), (0x30000, 0x10000),
        (0x10000, 0x4000), (0x14000, 0x4000), (0x18000, 0x4000),
    ]
    assert all(d.addr >= w.BOOT_END for d in dests)
    assert all(d.addr != w.SHADOW_BASE for d in dests)
    assert w.dest_covers_flash([d for d in dests if d.addr >= 0x40000])
    for boot in (0x0, 0x4000, 0x8000, 0xC000):
        with pytest.raises(w.WriteBlocked):
            w.dest_by_addr(boot, clone=True, late=False)
    scope = w.clone_scope(late=False)
    assert "not proven" in scope["summary"].lower()
    assert scope["full_chip"] is False
    assert w.describe_image(bytes(make_image(1)))["clone_full_chip"] is False


def test_switch_on_early_low_flash_job_on_the_fake(rig, monkeypatch):
    monkeypatch.setattr(w, "EARLY_FULL_CLONE_GO", True)
    image = make_image(1)
    nor = _bench_nor(image)
    world, bus = rig(nor, family="early")
    low = [d.addr for d in w.clone_dests(late=False) if d.addr < 0x40000]
    committed: list = []
    for i, addr in enumerate(low):
        out = _clone(
            image, bus, addr, reuse_kernel=(i > 0), reset=(i + 1 == len(low)), rollback=committed
        )
        assert out.ok
        committed.append((out.dest, out.preread))
    assert bus.erases == low
    assert all(a >= w.BOOT_END for a in bus.erases + bus.programs)
    assert not any(a < 0x20000 and a + CHUNK > 0x1F000 for a in bus.programs)
    assert world.nor[0:0x10000] == nor[0:0x10000]
    assert world.nor[0x10000:0x1F000] == image[0x10000:0x1F000]
    assert world.nor[0x1F000:0x20000] == FF * 0x1000
    assert world.nor[0x20000:0x2FFF8] == image[0x20000:0x2FFF8]
    assert world.nor[0x30000:0x40000] == image[0x30000:0x40000]
    assert world.nor[0x40000:] == nor[0x40000:]
    assert world.uploads == 1 and bus.resets == 1
    assert (0, 2048) in world.reads  # boot was read for the compare


def test_switch_on_refuses_when_the_boot_block_differs(rig, monkeypatch):
    monkeypatch.setattr(w, "EARLY_FULL_CLONE_GO", True)
    image = make_image(1)
    nor = _bench_nor(image)
    nor[0x9000] ^= 0x10
    world, bus = rig(nor, family="early")
    before = bytes(world.nor)
    with pytest.raises(w.WriteBlocked) as ctx:
        _clone(image, bus, 0x40000)
    assert "boot block" in str(ctx.value)
    assert bus.erases == [] and bytes(world.nor) == before


def test_switch_on_refuses_a_module_that_answers_late(rig, monkeypatch):
    monkeypatch.setattr(w, "EARLY_FULL_CLONE_GO", True)
    image = make_image(1)
    world, bus = rig(_bench_nor(image), family="late")
    with pytest.raises(w.WriteBlocked) as ctx:
        _clone(image, bus, 0x14000)
    assert "did not answer as EARLY" in str(ctx.value)
    assert bus.erases == []


def test_switch_on_refuses_a_later_dest_without_the_boot_compare(rig, monkeypatch):
    monkeypatch.setattr(w, "EARLY_FULL_CLONE_GO", True)
    image = make_image(1)
    world, bus = rig(_bench_nor(image), family="early")
    world.alive = True
    w._job_state(bus)["family"] = "early"
    with pytest.raises(w.WriteBlocked):
        _clone(image, bus, 0x14000, reuse_kernel=True)
    assert bus.erases == []


# ---------------------------------------------- 1G1 is the target, not a block (2026-12-29)


def test_a_chevrolet_car_vin_is_not_an_unsupported_target():
    """A VIN starting 1G1 used to be refused. It is not a reason to refuse."""
    assert w._unsupported_write_target("early", "1G1FE1R70K0100000") is False
    assert w._unsupported_write_target("late", "1G1FE1R70K0100000") is False


def test_a_module_that_did_not_unlock_as_e92_is_still_refused():
    assert w._unsupported_write_target("unsupported", "") is True
    assert w._unsupported_write_target("unsupported", "1G1FE1R70K0100000") is True


def test_a_camaro_vin_module_is_written(rig):
    cam = "1G1FE1R70K0100000"
    image = make_image(1)
    image[w.VIN_ADDR : w.VIN_ADDR + 17] = cam.encode("ascii")
    world, bus = rig(make_image(2))
    world.vin = cam
    world.nor[w.VIN_ADDR : w.VIN_ADDR + 17] = cam.encode("ascii")
    out = w.execute_write(image=bytes(image), dest=0x40000, bus=bus, variant="early")
    assert out.ok and world.nor[0x40000:0x60000] == image[0x40000:0x60000]
