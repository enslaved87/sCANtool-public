"""EARLY/LATE E92 flash write using this product's SCPB-W1 SRAM helper.

One dest at a time on the live helper. Write entire is cal+OS+HAS.
LATE clone is sector dests 0x0–end except 0x1F000 (left FF). EARLY clone
is still entire plus VIN 0x10000/0xF000 until EARLY metal repeats those dests.
HAS dests 0x100000–0x380000 are enabled (HAS_PUBLIC_GO).

2026-12-28 safety pass: every dest is looked up in the tables here (a Dest
object too); the dest list family is checked against the module's security
seed; everything that can refuse runs before $6B; blank tails are no longer
replaced from a module that holds a different build; no reset is sent while
a boot tile is erased and unproven. EARLY_FULL_CLONE_GO is a bench switch
and is False.
"""

from __future__ import annotations

import hashlib
import time
import weakref
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from scantool_public.features.write_gate import WriteBlocked
from scantool_public.paths import (
    READS_DIR,
    WRITE_KERNEL,
    WRITES_DIR,
    add_vendor_to_path,
    ensure_user_dirs,
)

FLASH_SIZE = 0x400000
CHUNK = 0x1000
MAS_55AA_OFF = 0xBFFF8
MAS_55AA = b"\x55\xAA"
VIN_ADDR = 0x100B4
KERNEL_LOAD_ADDR = 0x40001000
TESTER_ID = 0x7E0
ECU_ID = 0x7E8
# Host pacing. Kernel copies $6C into SRAM then programs after the last
# 8 B — ACK is one SCPB at the end. Unpaced 512-frame blast overflowed
# Leaf TX FIFO (2026-08). Old 3 ms/frame + 300 ms cmd + per-frame recv
# made write-entire ~90 min. Send-all, then one ack.
# Budgets: cal 128 chunks < ~5 min wall; write-entire 960 chunks < ~15 min
# (erase + kernel $23 verify still have to fit).
CMD_GAP_S = 0.05
FRAME_GAP_S = 0.0005
BURST_GAP_S = 0.008
BURST_EVERY = 64
SKIP_TAIL_OFF = 0xF800
SKIP_TAIL_SIZE = 0x800
# Class holes used to refuse old skip-tail FULLREADs. SCPB-R2e reads them.
SKIP_TAIL_CLASS = (0x11F800, 0x3FF800)
# Last 2 KiB of 0x10000 window. $6C 0x1F000 hangs; leave FF.
MUTE_SKIP_TAIL = 0x1F800
# KernelMPC5674F: E92 byte-load machine-check windows. Not the 2 KiB …F800
# crash-guard. Metal 2026-09-27 LATE read 0x2F800 excluding these 8 B.
# EARLY uses the same holes; that donor was not read again. The full-read
# path now requests every other …F800 tail.
ECC_HOLES: tuple[tuple[int, int], ...] = ((0x0001FFF8, 8), (0x0002FFF8, 8))


def in_ecc_hole(addr: int) -> bool:
    for lo, n in ECC_HOLES:
        if lo <= int(addr) < lo + n:
            return True
    return False
READ_N = 2048
# 2026-12-28: clone text for the blank-tail rule and the VIN page rule. The
# old lines said blank tails always come from the connected module.
SKIP_TAIL_SCOPE_TEXT = (
    "Blank 2 KiB tails of an old skip-tail read are taken from this module "
    "only where it holds the same build, else from a same-OS "
    "{OSID}_SKIP_TAILS.bin, else the clone is refused."
)
EARLY_VIN_PAGE_NEED_TEXT = (
    "The spare's VIN page past 0x13FFF must be blank or equal to the image. "
    "The helper erases only the first 16 KiB of that dest."
)
HUNG_KERNEL_MSG = (
    "Hung kernel: power-cycle B+ 8-10 s. Software reset is useless while the helper is silent."
)
# Dual-module HAS dests (0x100000–0x380000). Off refuses them.
HAS_PUBLIC_GO = True
EARLY_WRITE_GO = True
LATE_WRITE_GO = True
# Dest 2+ keeps the live W1 (Write entire / calibration). Kernel zeros
# LMSR+HSR before each $6B/$6C so leftover select bits cannot over-erase
# neighbors (HAS H0 2026-09-06). Reset to stock after the last dest.
ALLOW_REUSE_KERNEL = True
# 2026-12-28: EARLY full clone list (VIN tiles + low flash, boot compared and
# never written). Shown on an emulated flash controller only. It has never
# run on an EARLY module. Nothing in the GUI or any default path sets this.
# Keep it False in a public build until the bench procedure has been run.
EARLY_FULL_CLONE_GO = False
# 2026-12-28: a usable module voltage below this refuses the write before
# the helper is uploaded. No reading (bare bench module) does not refuse.
# 2026-12-29: was 12.0. A good battery with key on and engine off can read a
# little under that, and v1.0.12 wrote there with a warning only.
WRITE_MIN_BATTERY_V = 11.0
WRITE_WARN_BATTERY_V = 12.0
# 2026-12-28: the shipped helper build. A blob that does not match is never
# uploaded. Update this line when write_kernel.bin is rebuilt on purpose.
WRITE_KERNEL_SHA256 = "dee1799bae628f76918d8082d1e6f889fbea0f8e13d5168c11b32200e1885742"
# Boot block. A dest below this is boot.
BOOT_END = 0x10000
# $6C here hangs the helper. No chunk may touch it.
NEVER_PROGRAM: tuple[tuple[int, int], ...] = ((0x1F000, 0x1000),)
PROGRAM_ACK_TIMEOUT_S = 60.0

LogFn = Callable[[str], None]


@dataclass(frozen=True)
class Dest:
    addr: int
    size: int
    name: str
    dual_module: bool = False


# EARLY clone only: VIN page as one dest (AND-only after first 16 KiB).
# LATE clone uses 16 KiB VIN tiles in LATE_CLONE_LOW.
VIN_DEST = Dest(0x10000, 0xF000, "VIN 0x10000")
# LATE metal 2026-09-14. Boot last. 0x1C000 is 12 KiB — do not $6C 0x1F000.
LATE_FULLCHIP_GO = True
LATE_CLONE_LOW: tuple[Dest, ...] = (
    Dest(0x1C000, 0x3000, "LAS 0x1C000"),
    Dest(0x20000, 0x10000, "LAS 0x20000"),
    Dest(0x30000, 0x10000, "LAS 0x30000"),
    Dest(0x10000, 0x4000, "VIN 0x10000"),
    Dest(0x14000, 0x4000, "VIN 0x14000"),
    Dest(0x18000, 0x4000, "VIN 0x18000"),
    Dest(0xC000, 0x4000, "Boot 0xC000"),
    Dest(0x8000, 0x4000, "Boot 0x8000"),
    Dest(0x4000, 0x4000, "Boot 0x4000"),
    Dest(0x0, 0x4000, "Boot 0x0"),
)
SHADOW_BASE = 0x00FFC000
SHADOW_SIZE = 0x4000
SHADOW_DEST = Dest(SHADOW_BASE, SHADOW_SIZE, "Shadow NVPWD")

PROVEN_DESTS: tuple[Dest, ...] = (
    Dest(0x40000, 0x20000, "LAS 0x40000"),
    Dest(0x60000, 0x20000, "LAS 0x60000"),
    Dest(0x80000, 0x40000, "MAS 0x80000"),
    Dest(0xC0000, 0x40000, "OS MID 0xC0000"),
    Dest(0x100000, 0x80000, "HAS H0", True),
    Dest(0x180000, 0x80000, "HAS H1", True),
    Dest(0x200000, 0x80000, "HAS H2", True),
    Dest(0x280000, 0x80000, "HAS H3", True),
    Dest(0x300000, 0x80000, "HAS H4", True),
    Dest(0x380000, 0x80000, "HAS H5", True),
)


# 2026-12-28: EARLY full clone list, used only when EARLY_FULL_CLONE_GO is
# True. Same tiles and order as the LATE low list, without the boot tiles
# and without shadow. Boot is read and compared, never erased.
EARLY_CLONE_LOW: tuple[Dest, ...] = tuple(d for d in LATE_CLONE_LOW if d.addr >= BOOT_END)


@dataclass
class WritePlan:
    ok: bool
    dests: tuple[Dest, ...]
    image: bytes
    variant: str
    shadow: bytes = b""
    # 2026-12-28: True when the image has the old reader's blank 2 KiB tails.
    skip_tail: bool = False
    # 2026-12-28 (review): True when clone_preflight found the module to hold
    # the image's build before the first erase of the job.
    module_same: bool = False


@dataclass
class WriteOutcome:
    ok: bool
    error: str = ""
    dests_done: int = 0
    path: str = ""
    preread: bytes = b""
    dest: Dest | None = None


def write_kernel_present() -> bool:
    return WRITE_KERNEL.is_file() and WRITE_KERNEL.stat().st_size > 100


def write_kernel_is_shipped_build() -> bool:
    """2026-12-28: True when the helper blob is byte-for-byte the pinned build."""
    try:
        blob = WRITE_KERNEL.read_bytes()
    except OSError:
        return False
    return hashlib.sha256(blob).hexdigest() == WRITE_KERNEL_SHA256


def erase_span(addr: int) -> tuple[int, int]:
    """(base, size) of the one block the helper erases for $6B addr.

    2026-12-28: mirror of select_bits() in write_kernel/main.c. A dest that
    is longer than this is programmed over flash that was not erased.
    """
    a = int(addr)
    if SHADOW_BASE <= a < SHADOW_BASE + SHADOW_SIZE:
        return SHADOW_BASE, SHADOW_SIZE
    if a < 0 or a >= FLASH_SIZE:
        raise WriteBlocked(f"Refused address 0x{a:X}.")
    if a < 0x20000:
        return a & ~0x3FFF, 0x4000
    if a < 0x40000:
        return a & ~0xFFFF, 0x10000
    if a < 0x80000:
        return a & ~0x1FFFF, 0x20000
    if a < 0x100000:
        return a & ~0x3FFFF, 0x40000
    return a & ~0x7FFFF, 0x80000


def _same_dest(a: Dest, b: Dest) -> bool:
    return a.addr == b.addr and a.size == b.size and bool(a.dual_module) == bool(b.dual_module)


def _all_known_dests() -> tuple[Dest, ...]:
    return PROVEN_DESTS + LATE_CLONE_LOW + (VIN_DEST, SHADOW_DEST)


def known_dest(addr: Dest | int, size: int | None = None) -> Dest:
    """2026-12-28: a dest from this module's own tables, or a refusal.

    Restore and rollback use this, so a caller cannot hand them a made-up
    address or length.
    """
    if isinstance(addr, Dest):
        for d in _all_known_dests():
            if _same_dest(d, addr):
                return d
        raise WriteBlocked(f"Refused dest 0x{addr.addr:X}: not a listed dest.")
    try:
        want = int(addr)
    except (TypeError, ValueError) as exc:
        raise WriteBlocked("One dest per kernel.") from exc
    for d in _all_known_dests():
        if d.addr == want and (size is None or d.size == size):
            return d
    raise WriteBlocked(f"Refused dest 0x{want:X}: not a listed dest.")


def dest_covers_flash(dests: tuple[Dest, ...] | list[Dest]) -> bool:
    pos = 0x40000
    for dest in sorted(dests, key=lambda d: d.addr):
        if dest.addr != pos:
            return False
        pos += dest.size
    return pos == FLASH_SIZE


def dest_by_addr(addr: Dest | int, *, clone: bool = False, late: bool = False) -> Dest:
    # 2026-12-28: a Dest object used to be returned as given, so a script
    # could pass any address and length (0x1F000, boot, a wider span). It is
    # now looked up like an address and must equal the listed dest.
    if isinstance(addr, Dest):
        found = dest_by_addr(addr.addr, clone=clone, late=late)
        if not _same_dest(found, addr):
            raise WriteBlocked(f"Refused dest 0x{addr.addr:X}: not a listed dest.")
        return found
    if isinstance(addr, (tuple, list)):
        raise WriteBlocked("One dest per kernel.")
    try:
        want = int(addr)
    except (TypeError, ValueError) as exc:
        raise WriteBlocked("One dest per kernel.") from exc
    if clone:
        for dest in clone_dests(late=late, shadow=late):
            if dest.addr == want:
                return dest
        raise WriteBlocked(f"Refused dest 0x{want:X}.")
    if want == VIN_DEST.addr:
        raise WriteBlocked("VIN page is clone-only.")
    if want < 0x40000 or want == 0x1F000:
        raise WriteBlocked(f"Refused dest 0x{want:X}.")
    for dest in PROVEN_DESTS:
        if dest.addr == want:
            return dest
    raise WriteBlocked(f"Refused dest 0x{want:X}.")


def writable_dests() -> tuple[Dest, ...]:
    if HAS_PUBLIC_GO:
        return PROVEN_DESTS
    return tuple(d for d in PROVEN_DESTS if not d.dual_module)


def calibration_dests() -> tuple[Dest, ...]:
    """LAS 0x40000 / 0x60000 + MAS — what tuners call write calibration."""
    want = {0x40000, 0x60000, 0x80000}
    return tuple(d for d in writable_dests() if d.addr in want)


def entire_dests() -> tuple[Dest, ...]:
    """Cal + OS MID + HAS. Boot / VIN / 0x1F000 stay out."""
    dests = writable_dests()
    if not dest_covers_flash(dests):
        raise WriteBlocked("Write entire dests do not tile 0x40000–4 MiB.")
    return dests


def live_module_is_late(ident: dict | None = None, *, vin: str = "") -> bool:
    """True when the connected (or image) VIN is 2018+ — LATE dest list."""
    vin = (vin or (ident or {}).get("vin") or "").strip().upper()
    if len(vin) < 10:
        return False
    c = vin[9]
    table = "ABCDEFGHJKLMNPRSTVWXY"
    year = 0
    if c.isdigit() and int(c) <= 9:
        year = 2000 + int(c)
    elif c.upper() in table:
        year = 2010 + table.index(c.upper())
    return year >= 2018


def find_clone_shadow(image_path: Path | None) -> bytes | None:
    """16 KiB shadow dump next to the 4 MiB image. Not inside FULLREAD."""
    if image_path is None:
        return None
    p = Path(image_path)
    if not p.is_file():
        return None
    for c in (p.with_name(p.stem + "_SHADOW.bin"), p.with_suffix(".shadow.bin")):
        if c.is_file() and c.stat().st_size == SHADOW_SIZE:
            return c.read_bytes()
    # 2026-12-28: the folder search used to take the first *SHADOW*.bin by
    # name, which can be another module's dump. It is used only when every
    # 16 KiB candidate in the folder holds the same bytes.
    try:
        cands = sorted(p.parent.glob("*SHADOW*.bin"))
    except OSError:
        cands = []
    blobs: list[bytes] = []
    for c in cands:
        try:
            if c.is_file() and c.stat().st_size == SHADOW_SIZE:
                blobs.append(c.read_bytes())
        except OSError:
            continue
    if blobs and all(b == blobs[0] for b in blobs):
        return blobs[0]
    return None


def shadow_dump_usable(shadow: bytes) -> bool:
    """2026-12-28: False for a dump that would leave an illegal password.

    A blank or zeroed 8-byte password at 0x3DD8 is what a failed read looks
    like. Programming it removes the module's serial-boot password.
    """
    if len(shadow) != SHADOW_SIZE:
        return False
    if shadow == b"\xff" * SHADOW_SIZE or shadow == b"\x00" * SHADOW_SIZE:
        return False
    pwd = bytes(shadow[0x3DD8 : 0x3DD8 + 8])
    return pwd not in (b"\xff" * 8, b"\x00" * 8)


def clone_dests(*, late: bool = False, shadow: bool = False) -> tuple[Dest, ...]:
    """LATE: sector dests including boot (skip 0x1F000). EARLY: entire + VIN 0xF000."""
    base = tuple(entire_dests())
    if late and LATE_FULLCHIP_GO:
        extra = LATE_CLONE_LOW + ((SHADOW_DEST,) if shadow else ())
        return base + extra
    if not late and EARLY_FULL_CLONE_GO:
        # 2026-12-28: bench switch. Off in every shipped path.
        return base + EARLY_CLONE_LOW
    return base + (VIN_DEST,)


def clone_scope(*, late: bool = False, shadow: bool = False) -> dict:
    dests = clone_dests(late=late, shadow=shadow)
    if late and LATE_FULLCHIP_GO:
        return {
            "full_chip": False,
            "late": True,
            "dests": dests,
            "writes": (
                "Calibration, OS, and HAS (same as Write entire)",
                "Low flash 0x1C000 (12 KiB), 0x20000, 0x30000",
                "VIN tiles 0x10000 / 0x14000 / 0x18000 from the image",
                "Boot tiles 0xC000 / 0x8000 / 0x4000 / 0x0",
                "Shadow / NVPWD (16 KiB @ 0xFFC000) when a shadow dump sits next to the image",
                SKIP_TAIL_SCOPE_TEXT,
            ),
            "does_not_write": (
                "4 KiB at 0x1F000 — left erased FF (helper does not complete that dest)",
                "Immobilizer / BCM — a different module on the vehicle",
            ),
            "need": (
                "This dest list is LATE only. The spare must already be LATE E92.",
                "The spare does not need the same OS ID or VIN — those come from the image.",
                "After clone, pair the vehicle BCM or the engine may not start.",
            ),
            "impossible": (
                "4 KiB at 0x1F000 cannot be programmed with this helper.",
                "A different-family module cannot be turned into this one.",
                "EARLY modules still use the smaller clone dest list.",
            ),
            "summary": (
                "LATE clone writes the chip except 4 KiB at 0x1F000 (left FF) "
                "and the immobilizer/BCM. Shadow/NVPWD is cloned when a 16 KiB "
                "shadow dump sits next to the image. " + SKIP_TAIL_SCOPE_TEXT + " The spare must "
                "already be LATE E92."
            ),
        }
    if EARLY_FULL_CLONE_GO:
        # 2026-12-28: bench switch text. Says what is and is not proven.
        return {
            "full_chip": False,
            "late": False,
            "dests": dests,
            "writes": (
                "Calibration, OS, and HAS (same as Write entire)",
                "Low flash 0x1C000 (12 KiB), 0x20000, 0x30000",
                "VIN tiles 0x10000 / 0x14000 / 0x18000 from the image",
            ),
            "does_not_write": (
                "Boot block (0x00000–0x0FFFF) — read and compared; the clone "
                "is refused when it differs from the image",
                "4 KiB at 0x1F000 — left erased FF (helper does not complete that dest)",
                "Shadow / NVPWD — not cloned on EARLY",
                "Immobilizer / BCM — a different module on the vehicle",
            ),
            "need": (
                "The spare must already be EARLY E92 with the same boot block as the image.",
                "After clone, pair the vehicle BCM or the engine may not start.",
            ),
            "impossible": (
                "The low flash and VIN tile dests are not proven on an EARLY module. "
                "They were run on an emulated flash controller only.",
                "A different-family module cannot be turned into this one.",
            ),
            "summary": (
                "EARLY bench clone: not proven on an EARLY module. Writes calibration, "
                "OS, HAS, VIN tiles and low flash. Boot is compared, not written. "
                "0x1F000 is left FF. Shadow is not cloned."
            ),
        }
    return {
        "full_chip": False,
        "late": False,
        "dests": dests,
        "writes": (
            "Calibration (LAS 0x40000 / 0x60000 + MAS)",
            "Operating system (OS MID 0xC0000)",
            "High flash (HAS 0x100000–end of chip)",
            "VIN page from the image (0x10000–0x1EFFF)",
        ),
        "does_not_write": (
            "Boot block (0x00000–0x0FFFF) — EARLY metal dests not proven yet",
            "4 KiB at 0x1F000 — this helper does not complete that dest",
            "Low flash 0x20000–0x3FFFF — EARLY metal dests not proven yet",
            "Immobilizer / BCM — a different module on the vehicle",
        ),
        "need": (
            "The spare must already be the same EARLY or LATE E92 family.",
            "The spare does not need the same OS ID or VIN — those come from the image.",
            EARLY_VIN_PAGE_NEED_TEXT,
            "After clone, pair the vehicle BCM or the engine may not start.",
        ),
        "impossible": (
            "EARLY clone is not a full-chip copy until those dests are metal-proven.",
            "A different-family module cannot be turned into this one.",
        ),
        "summary": (
            "EARLY clone is not a full-chip copy. It writes calibration, OS, HAS, "
            "and VIN from the image. LATE clone writes boot plus the rest of the "
            "chip except 0x1F000 and immobilizer/BCM. " + SKIP_TAIL_SCOPE_TEXT + " The spare must already "
            "be the same family."
        ),
    }


def clone_confirm_text(
    *, minutes: tuple[int, int] | None = None, late: bool = False, shadow: bool = False
) -> str:
    scope = clone_scope(late=late, shadow=shadow)
    lines = [
        scope["summary"],
        "",
        "Writes:",
        *[f"  • {x}" for x in scope["writes"]],
        "",
        "Does not write:",
        *[f"  • {x}" for x in scope["does_not_write"]],
        "",
        "Required:",
        *[f"  • {x}" for x in scope["need"]],
        "",
        "Not possible:",
        *[f"  • {x}" for x in scope["impossible"]],
        "",
        "Dests in this job:",
        *[f"  • {d.name}  {d.size // 1024} KiB" for d in scope["dests"]],
    ]
    if minutes:
        lo, hi = minutes
        lines.append(
            f"\nExpect about {lo}–{hi} minutes. Solid B+. Do not key-off."
        )
    return "\n".join(lines)


def describe_image(image: bytes) -> dict:
    """Preview for the Write tab. No bus."""
    vin = image_vin(image)
    holes = skip_tail_holes(image) if len(image) == FLASH_SIZE else ()
    cal = ""
    if len(image) >= 0x40018:
        raw = bytes(image[0x40010:0x40018])
        cal = "".join(chr(b) for b in raw if 0x30 <= b <= 0x39)
    os_ascii = ""
    if len(image) >= 0xC0118:
        raw = bytes(image[0xC0110:0xC0118])
        os_ascii = "".join(chr(b) for b in raw if 0x30 <= b <= 0x39)
    lo_c, hi_c = estimate_write_minutes(calibration_dests())
    try:
        lo_e, hi_e = estimate_write_minutes(entire_dests())
    except WriteBlocked:
        lo_e, hi_e = 12, 16
    try:
        lo_k, hi_k = estimate_write_minutes(
            clone_dests(late=live_module_is_late(vin=vin or ""))
        )
    except WriteBlocked:
        lo_k, hi_k = lo_e, hi_e + 1
    return {
        "vin": vin,
        "cal_ascii": cal,
        "os_ascii": os_ascii,
        "skip_tails": len(holes),
        "skip_tail_splice": bool(holes),
        "cal_minutes": (lo_c, hi_c),
        "entire_minutes": (lo_e, hi_e),
        "clone_minutes": (lo_k, hi_k),
        "clone_full_chip": False,
        "size": len(image),
    }


def image_vin(image: bytes) -> str:
    if len(image) < VIN_ADDR + 17:
        return ""
    raw = bytes(image[VIN_ADDR : VIN_ADDR + 17])
    if raw == b"\xff" * 17 or raw == b"\x00" * 17:
        return ""
    try:
        text = raw.decode("ascii")
    except UnicodeDecodeError:
        return ""
    vin = "".join(c for c in text if c.isalnum())
    return vin.upper() if len(vin) == 17 else ""


def image_ecu_warnings(image: bytes, live_vin: str, live_osid: str) -> tuple[str, ...]:
    """Wrong-file checks. Boot is not written, so OS/boot pairing matters."""
    out: list[str] = []
    img_vin = image_vin(image)
    live = "".join(c for c in (live_vin or "") if c.isalnum()).upper()
    if len(live) == 17:
        if not img_vin:
            out.append(f"Image has no VIN at 0x{VIN_ADDR:X}; ECU VIN is {live}.")
        elif img_vin != live:
            out.append(f"Image VIN {img_vin} != ECU VIN {live}.")
    osid = (live_osid or "").strip()
    if len(osid) >= 7:
        needle = osid.encode("ascii", "ignore")
        if needle and needle not in image:
            out.append(
                f"ECU CAL {osid} is not in this image. Boot on the ECU is not rewritten."
            )
    return tuple(out)


def estimate_write_minutes(dests: tuple[Dest, ...] | list[Dest]) -> tuple[int, int]:
    """Host-side band. HAS erase/program dominates the upper end."""
    chunks = sum(max(1, d.size // CHUNK) for d in dests)
    host_s = chunks * chunk_host_s()
    host_s += sum(40.0 if d.dual_module else 8.0 for d in dests)
    lo = max(1, int(host_s / 60))
    hi = max(lo + 1, int(host_s * 2.2 / 60) + (8 if any(d.dual_module for d in dests) else 2))
    return lo, hi


def blank_probe_addrs(dest: Dest) -> tuple[int, ...]:
    if dest.dual_module:
        return (dest.addr, dest.addr + 0x10)
    return (dest.addr,)


def neighbor_probes(dest: Dest) -> tuple[tuple[str, int, int], ...]:
    items = [
        ("boot", 0x0, 16),
        ("vin", VIN_ADDR, 17),
        ("las_40000", 0x40000, 16),
        ("las_60000", 0x60000, 16),
        ("mas", 0x80000, 16),
        ("bfff8", MAS_55AA_OFF, 2),
        ("mid", 0xC0000, 16),
        ("has_h0", 0x100000, 16),
    ]
    lo, hi = dest.addr, dest.addr + dest.size
    out: list[tuple[str, int, int]] = []
    for name, addr, n in items:
        if lo <= addr < hi:
            continue
        out.append((name, addr, n))
    if dest.dual_module:
        prev_has = dest.addr - dest.size
        nxt = dest.addr + dest.size
        if prev_has >= 0x100000:
            out.append((f"has_{prev_has:x}", prev_has, 16))
        if nxt < FLASH_SIZE:
            out.append((f"has_{nxt:x}", nxt, 16))
    return tuple(out)


def skip_tail_windows(lo: int = 0x10000, hi: int = FLASH_SIZE) -> tuple[int, ...]:
    """Last 2 KiB of each 64 KiB window. Older SCPB-R2 $23 filled these 0xFF."""
    if hi <= lo:
        return ()
    out: list[int] = []
    if lo >= 0x00EFC000:
        return ()
    window = lo & ~0xFFFF
    while window < hi:
        tail = window + SKIP_TAIL_OFF
        if lo <= tail < hi:
            out.append(tail)
        window += 0x10000
    return tuple(out)


def _tail_is_reader_hole(block: bytes, tail_addr: int) -> bool:
    """True when the 2 KiB is this reader's 0xFF fill (55AA in MAS does not count)."""
    if len(block) != SKIP_TAIL_SIZE:
        return False
    buf = bytearray(block)
    if tail_addr <= MAS_55AA_OFF < tail_addr + SKIP_TAIL_SIZE:
        i = MAS_55AA_OFF - tail_addr
        buf[i : i + 2] = b"\xff\xff"
    return bytes(buf) == b"\xff" * SKIP_TAIL_SIZE


def skip_tail_holes(image: bytes, lo: int = 0x10000, hi: int | None = None) -> tuple[int, ...]:
    if hi is None:
        hi = min(len(image), FLASH_SIZE)
    found: list[int] = []
    for addr in skip_tail_windows(lo, hi):
        if addr + SKIP_TAIL_SIZE > len(image):
            found.append(addr)
            continue
        if _tail_is_reader_hole(image[addr : addr + SKIP_TAIL_SIZE], addr):
            found.append(addr)
    return tuple(found)


def image_os_ascii(image: bytes) -> str:
    if len(image) >= 0xC0118:
        raw = bytes(image[0xC0110:0xC0118])
        if all(0x30 <= b <= 0x39 for b in raw):
            return raw.decode("ascii")
    return ""


_OVERLAY_MEMO: dict[str, bytes | None] = {}


def find_skip_tail_overlay(image: bytes, image_path: Path | None = None) -> bytes | None:
    """Same-OS 4 MiB overlay that still holds …F800 bytes R2 dumps omit.

    Only `{OSID}_SKIP_TAILS.bin` — never a different OS glob. Look beside the
    image, then Documents reads/writes.
    """
    os_ascii = image_os_ascii(image)
    if not os_ascii:
        return None
    parent = ""
    if image_path is not None:
        p = Path(image_path)
        try:
            parent = str((p.parent if p.is_file() or p.suffix else p).resolve())
        except OSError:
            parent = str(p)
    name = f"{os_ascii}_SKIP_TAILS.bin"
    dirs: list[Path] = []
    if image_path is not None:
        p = Path(image_path)
        if p.is_file() or p.suffix:
            dirs.append(p.parent)
        elif p.is_dir():
            dirs.append(p)
    dirs.extend([READS_DIR, WRITES_DIR])
    seen: set[str] = set()
    found: bytes | None = None
    for d in dirs:
        c = d / name
        try:
            key = str(c.resolve())
        except OSError:
            continue
        if key in seen or not c.is_file():
            continue
        seen.add(key)
        st = c.stat()
        if st.st_size >= FLASH_SIZE:
            # 2026-12-28: the memo used to be keyed by OS and folder only, so
            # a file added or replaced while the program was open was never
            # seen. Keyed by path, size and time now. A miss is not cached.
            memo_key = f"{key}|{st.st_size}|{st.st_mtime_ns}"
            if memo_key not in _OVERLAY_MEMO:
                _OVERLAY_MEMO.clear()
                _OVERLAY_MEMO[memo_key] = c.read_bytes()[:FLASH_SIZE]
            found = _OVERLAY_MEMO[memo_key]
            break
    del parent
    return found


def _tail_context(buf: bytes, dest: Dest, tail: int) -> bytes:
    """Bytes of the 64 KiB window before a tail, as far as the dest holds them."""
    lo = max(dest.addr, tail - SKIP_TAIL_OFF)
    return bytes(buf[lo - dest.addr : tail - dest.addr])


def _windows_equal(a: bytes, b: bytes, lo: int, hi: int) -> bool:
    """Two full images are equal from lo to hi, the ...F800 tails left out."""
    return len(a) == len(b) and all(
        a[p : p + SKIP_TAIL_OFF] == b[p : p + SKIP_TAIL_OFF] for p in range(lo, hi, 0x10000)
    )


def _no_tail_source_text(dest: Dest, tail: int) -> str:
    return (
        f"{dest.name}: the image has no data for 2 KiB at 0x{tail:X} "
        "(old skip-tail read) and neither this module nor a "
        "{OSID}_SKIP_TAILS.bin is shown to hold the same build there. Put a "
        "complete same-OS read next to the image under that name, or use a "
        "complete read. Nothing was erased."
    )


def splice_skip_tails(
    payload: bytes,
    dest: Dest,
    preread: bytes,
    log: LogFn,
    overlay: bytes | None = None,
    *,
    skip_tail_image: bool = True,
    image: bytes = b"",
    module_same: bool = False,
) -> bytes:
    """Fill the old reader's blank …F800 tails. Raises before anything is erased.

    Never program 0x1F800 (mute dest). Overlay is omitted kernel data from
    other dumps of this OS, not invented bytes.

    2026-12-28: a blank tail used to be replaced by whatever the connected
    module held there, whatever its contents. A complete image has 8 to 16
    tails that really are blank, so those got bytes from the old flash, and
    a skip-tail image cloned onto a module with a different OS got 2 KiB of
    the old OS in every 64 KiB. Rules now:
      - complete image (skip_tail_image False): nothing is replaced.
      - live flash is used only when the whole module was found to hold this
        build before the first erase (module_same) and the bytes before the
        tail are equal. Equal bytes before the tail are not enough: images of
        different builds here share them and differ in the tail, boot too.
      - else the same-OS overlay, when it has data there. For the boot tail
        the overlay must hold the same boot block.
      - else FF, when the module or the overlay is shown to hold this build
        and is blank there.
      - else the write is refused.
    A blank window before the tail is no proof that the tail is blank: real
    images hold data at 0xBF800 and 0x3FF800 behind 62 blank KiB.
    """
    if len(payload) != dest.size or len(preread) != dest.size:
        raise WriteBlocked(
            f"{dest.name} splice size payload={len(payload)} preread={len(preread)}"
        )
    if not skip_tail_image:
        return bytes(payload)
    ov_boot = bool(overlay) and _windows_equal(image, overlay, 0, BOOT_END)
    ov_os = bool(overlay) and _windows_equal(image, overlay, 0xC0000, FLASH_SIZE)
    buf = bytearray(payload)
    n = 0
    for tail in skip_tail_windows(dest.addr, dest.addr + dest.size):
        off = tail - dest.addr
        if tail == MUTE_SKIP_TAIL:
            continue
        if not _tail_is_reader_hole(bytes(buf[off : off + SKIP_TAIL_SIZE]), tail):
            continue
        live = preread[off : off + SKIP_TAIL_SIZE]
        ctx = _tail_context(payload, dest, tail)
        live_ok = module_same and _tail_context(preread, dest, tail) == ctx
        ov = b""
        if overlay and len(overlay) == FLASH_SIZE:
            ov = overlay[tail : tail + SKIP_TAIL_SIZE]
        ov_data = bool(ov) and not _tail_is_reader_hole(ov, tail)
        ov_ok = bool(ov) and (
            ov_boot
            if tail < BOOT_END
            else ov_os and overlay[max(dest.addr, tail - SKIP_TAIL_OFF) : tail] == ctx
        )
        if live_ok and not _tail_is_reader_hole(live, tail):
            src, origin = live, "live NOR"
        elif ov_data and (ov_ok or tail >= BOOT_END):
            src, origin = ov, "OS overlay"
        elif live_ok:
            src, origin = live, "live NOR"
        elif ov_ok:
            src, origin = ov, "OS overlay"
        else:
            raise WriteBlocked(_no_tail_source_text(dest, tail))
        buf[off : off + SKIP_TAIL_SIZE] = src
        n += 1
        if src == b"\xff" * SKIP_TAIL_SIZE:
            log(f"  skip-tail 0x{tail:X} is FF in image and in {origin}")
        else:
            log(f"  skip-tail 0x{tail:X} filled from {origin}")
    if n:
        log(f"  spliced {n} skip-tail(s) on {dest.name}")
    return bytes(buf)


def overprogram_conflict(dest: Dest, preread: bytes, payload: bytes) -> int | None:
    """First address that would be programmed over live data without an erase.

    2026-12-28: the helper erases one block per $6B (erase_span). A dest
    longer than that block (the 60 KiB VIN dest: 16 KiB erased) programs
    the rest over what is there. Flash only clears bits, so differing data
    turns into a mix of both and the restore cannot put it back. Each
    8-byte word past the erased block must be blank or already equal.
    """
    base, span = erase_span(dest.addr)
    if base != dest.addr:
        return dest.addr
    start = base + span - dest.addr
    blank = b"\xff" * 8
    for off in range(start, dest.size, 8):
        live = preread[off : off + 8]
        if live != blank and live != payload[off : off + 8]:
            return dest.addr + off
    return None


def build_payload(
    plan: "WritePlan",
    dest: Dest,
    preread: bytes,
    log: LogFn,
    *,
    clone: bool = False,
    image_path: Path | None = None,
) -> bytes:
    """Everything that will be programmed into dest. No bus traffic.

    2026-12-28: this ran after the erase. A refusal here (splice, shadow
    size, overlay file error) left a blank dest to be put back. It now runs
    before $6B.
    """
    if dest.addr == SHADOW_DEST.addr:
        payload = bytes(plan.shadow)
        if len(payload) != dest.size:
            raise WriteBlocked("Shadow/NVPWD payload missing.")
        return payload
    payload = bytes(plan.image[dest.addr : dest.addr + dest.size])
    if len(payload) != dest.size or dest.size % CHUNK:
        raise WriteBlocked(f"{dest.name} payload {len(payload)} != {dest.size}")
    overlay = (
        find_skip_tail_overlay(plan.image, image_path)
        if clone and plan.skip_tail
        else None
    )
    payload = splice_skip_tails(
        payload,
        dest,
        preread,
        log,
        overlay=overlay,
        skip_tail_image=bool(clone and plan.skip_tail),
        image=plan.image,
        module_same=plan.module_same,
    )
    buf = bytearray(payload)
    if dest.addr <= MAS_55AA_OFF < dest.addr + dest.size:
        off = MAS_55AA_OFF - dest.addr
        buf[off : off + 2] = MAS_55AA
    # 2026-12-28: the two 8-byte ECC holes are never read back, so they are
    # never programmed either. They used to get whatever the file held.
    for lo, n in _skip_ranges(dest.addr, dest.addr + dest.size):
        buf[lo - dest.addr : lo - dest.addr + n] = b"\xff" * n
    for lo, n in NEVER_PROGRAM:
        if lo < dest.addr + dest.size and dest.addr < lo + n:
            raise WriteBlocked(f"{dest.name} overlaps 0x{lo:X}, which is never programmed.")
    return bytes(buf)


def prepare_image(
    raw: bytes, *, mas_marker: bool = True, splice_skip_tails: bool = False
) -> bytes:
    if len(raw) != FLASH_SIZE:
        raise WriteBlocked("Image must be exactly 4 MiB.")
    holes = skip_tail_holes(raw)
    class_holes = tuple(a for a in SKIP_TAIL_CLASS if a in holes)
    if class_holes and not splice_skip_tails:
        raise WriteBlocked(
            "Image looks like an SCPB-R2 skip-tail FULLREAD "
            f"({', '.join(hex(a) for a in class_holes)}). Use a complete 4 MiB dump."
        )
    out = bytearray(raw)
    if mas_marker:
        out[MAS_55AA_OFF : MAS_55AA_OFF + 2] = MAS_55AA
    return bytes(out)


def _is_early(variant: str, seed_len: int) -> bool:
    if seed_len >= 5:
        return False
    if seed_len == 2:
        return True
    return (variant or "").strip().lower() == "early"


def _is_late(variant: str, seed_len: int) -> bool:
    if seed_len == 2:
        return False
    if seed_len >= 5:
        return True
    return (variant or "").strip().lower() == "late"


def _unsupported_write_target(variant: str, vin: str = "") -> bool:
    """True only when the module did not unlock as EARLY or LATE E92.

    2026-12-29: a VIN prefix used to be refused here as well. The seed-key
    gate, the image match, the voltage gate and the preflight already
    cover a write. vin stays in the signature for the callers.
    """
    del vin
    return (variant or "").strip().lower() == "unsupported"


def plan_write(
    image: bytes,
    *,
    dest: Dest | int | None = None,
    variant: str,
    seed_len: int = 0,
    clone: bool = False,
    shadow: bytes = b"",
    late: bool | None = None,
) -> WritePlan:
    if dest is None:
        raise WriteBlocked("One dest per kernel.")
    if _unsupported_write_target(variant):
        raise WriteBlocked("Write refused for this module.")
    if _is_late(variant, seed_len):
        if not LATE_WRITE_GO:
            raise WriteBlocked("LATE write is not enabled.")
        kind = "late"
    elif _is_early(variant, seed_len):
        if not EARLY_WRITE_GO:
            raise WriteBlocked("EARLY write is not enabled.")
        kind = "early"
    else:
        raise WriteBlocked("Flash write is EARLY or LATE E92 only.")
    # 2026-12-28: a Dest object is checked against the dest list like an
    # address. `late` picks the clone list when the caller's variant word
    # does not (the GUI always says "early" and passes late separately).
    late_list = (kind == "late") if late is None else bool(late)
    chosen = dest_by_addr(dest, clone=clone, late=late_list)
    prepared = prepare_image(
        image,
        mas_marker=(kind == "early" and not clone),
        splice_skip_tails=clone,
    )
    holes = skip_tail_holes(image)
    skip_tail = any(a in holes for a in SKIP_TAIL_CLASS)
    sh = bytes(shadow) if shadow else b""
    if chosen.addr == SHADOW_DEST.addr and len(sh) != SHADOW_SIZE:
        raise WriteBlocked(
            "Shadow/NVPWD clone needs a 16 KiB shadow dump next to the image."
        )
    if sh and (chosen.addr == SHADOW_DEST.addr or (clone and late_list)):
        # 2026-12-28: a blank or zeroed dump is a failed read. Checked on
        # every dest of a LATE clone, so the job is refused at dest 1 and
        # not after the boot tiles, where a refusal means a full rollback.
        if not shadow_dump_usable(sh):
            raise WriteBlocked(
                "Shadow/NVPWD dump has a blank password. It is not programmed."
            )
    return WritePlan(
        ok=True,
        dests=(chosen,),
        image=prepared,
        variant=kind,
        shadow=sh,
        skip_tail=skip_tail,
    )


def after_erase_decision(
    *,
    dest: Dest,
    blank_ok: bool,
    neighbors_ok: bool,
    stop: bool,
) -> str:
    """What to do after $6B. Neighbor fail is not permission to leave a blank dest."""
    del dest
    if not blank_ok:
        return "abort_no_program"
    if stop or not neighbors_ok:
        return "restore_then_abort"
    return "program"


def abort_restore_plan(
    *,
    erased: bool,
    dirty: bool,
    blank_ok: bool,
    verified: bool,
    has_preread: bool,
    allow_restore: bool = True,
) -> str:
    """What to do when execute_write faults after $6B.

    verified means dump-match passed, or preread was already written back.
    It is not "$6C ACKs arrived" — a dest can be fully transmitted and still
    mismatch. blank_ok is the post-erase probe and is stale once any $6C ran.
    allow_restore is False when $23 itself failed (state unknown — do not touch).
    AND-only NOR cannot overlay preread onto a dest that already saw program.
    """
    if verified or not allow_restore or not erased or not has_preread:
        return "none"
    if dirty:
        return "erase_then_program"
    if blank_ok:
        return "program"
    return "none"


# 2026-12-28: per-bus notes for one helper session. Family is what the
# module's security seed said at upload. It dies with the
# bus object.
_JOB_STATE: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()
_JOB_STATE_BY_ID: dict[int, dict] = {}
# 2026-12-28 (review): the same boot list for the whole program. The GUI
# opens a new bus for the next job, so a list on the bus alone is forgotten
# and the next click would reset a module whose boot is erased. Emptied when
# a module answers from its own software or takes a new helper.
_BOOT_UNPROVEN: dict[int, str] = {}


def _job_state(bus) -> dict:
    if bus is None:
        return {}
    try:
        st = _JOB_STATE.get(bus)
        if st is None:
            st = {}
            _JOB_STATE[bus] = st
        return st
    except TypeError:
        return _JOB_STATE_BY_ID.setdefault(id(bus), {})


def _mark_boot_unsafe(dest: Dest) -> None:
    if dest.addr < BOOT_END:
        _BOOT_UNPROVEN[dest.addr] = dest.name


def _clear_boot_unsafe(dest: Dest) -> None:
    _BOOT_UNPROVEN.pop(dest.addr, None)


def boot_unsafe_note() -> str:
    """Text for the user when a boot tile is erased and not proven good."""
    names = list(_BOOT_UNPROVEN.values())
    if not names:
        return ""
    return (
        f" BOOT IS NOT COMPLETE ({', '.join(names)}). The reset was not sent. "
        "Do NOT power off or key off: the module may not start again. "
        "Keep B+ on and get help before doing anything else."
    )


def _hung_text() -> str:
    """2026-12-28 (review): never tell the user to power-cycle while a boot
    tile is unproven."""
    return boot_unsafe_note().strip() or HUNG_KERNEL_MSG


def _module_family(ext) -> str:
    """'early' or 'late' from the security seed the module gave, else ''."""
    name = str(getattr(getattr(ext, "variant", None), "name", "") or "").lower()
    return name if name in ("early", "late") else ""


def _battery_gate(ext, log: LogFn) -> None:
    """2026-12-28: refuse on a usable voltage reading below the floor."""
    read = getattr(ext, "read_battery_voltage_v", None)
    if read is None:
        return
    try:
        v = read()
    except Exception as exc:
        log(f"battery: no reading ({exc})")
        return
    if v is None or v < 1.0:
        log("battery: the module gave no usable voltage. Not checked.")
        return
    log(f"battery: {v:.1f} V")
    if v < WRITE_MIN_BATTERY_V:
        raise WriteBlocked(
            f"Module voltage {v:.1f} V is below {WRITE_MIN_BATTERY_V:.1f} V. "
            "Charge the battery or connect a supply. Nothing was erased."
        )
    if v < WRITE_WARN_BATTERY_V:
        log(f"WARN: module voltage {v:.1f} V is low. A charger or supply is recommended for a write.")


def restore_preread(
    bus,
    dest: Dest,
    preread: bytes,
    plan: str,
    ext,
    log: LogFn,
) -> None:
    """Write preread back. Dirty dests are erased first — AND-only NOR."""
    if plan == "none":
        return
    # 2026-12-28: only a listed dest is ever erased or programmed here.
    dest = known_dest(dest)
    if len(preread) != dest.size:
        raise WriteBlocked(f"{dest.name} preread {len(preread)} != {dest.size}")
    if plan == "erase_then_program":
        log(f"$6B {dest.name} before preread restore (AND-only NOR)")
        _mark_boot_unsafe(dest)
        erase_dest(bus, dest.addr, log, timeout_s=_erase_timeout(dest))
        time.sleep(0.4)
        for addr in blank_probe_addrs(dest):
            shot = _read_mem(ext, addr, 16)
            if shot != b"\xff" * 16:
                raise WriteBlocked(
                    f"{dest.name} did not blank before preread restore @ 0x{addr:X}"
                )
    elif plan != "program":
        raise WriteBlocked(f"unknown abort restore plan {plan!r}")
    log(f"$6C {dest.name} from preread after fault")
    _mark_boot_unsafe(dest)
    program_payload(bus, dest, preread, log)
    # 2026-12-28: "restored" used to mean "the frames were sent". The dest
    # is read back now (up to 128 KiB) before it is called restored.
    if dest.size <= 0x20000:
        back = _read_again(lambda: _read_mem_dest(ext, dest), dest.size)
        if not _payload_cmp(back, preread, dest):
            raise WriteBlocked(f"{dest.name} preread restore did not read back")
    _clear_boot_unsafe(dest)


def kernel_reset_allowed(kernel_alive: bool) -> bool:
    return bool(kernel_alive)


def parse_ack(frame: bytes) -> tuple[bool, int, str]:
    data = bytes(frame or b"")
    if len(data) >= 8 and data[4:8] == b"SCPB":
        addr = int.from_bytes(data[:4], "big")
        return True, addr, "ok"
    if len(data) >= 4 and data[:3] == b"ERR":
        snap = int.from_bytes(data[4:8], "big") if len(data) >= 8 else 0
        return False, snap, f"err {data[3]:02X}"
    return False, 0, "unrecognized"


def _sf(payload: bytes) -> bytes:
    body = bytes([len(payload) & 0x0F]) + payload
    return body.ljust(8, b"\x00")[:8]


def _raw_send(bus, data: bytes) -> None:
    import can

    msg = can.Message(
        arbitration_id=TESTER_ID,
        data=bytes(data)[:8].ljust(8, b"\x00"),
        is_extended_id=False,
    )
    last = None
    for attempt in range(16):
        try:
            bus.send(msg)
            return
        except Exception as exc:
            last = exc
            time.sleep(0.004 * (attempt + 1))
    raise WriteBlocked(f"CAN TX failed: {last}")


def _raw_recv(bus, timeout_s: float) -> bytes:
    end = time.time() + timeout_s
    while time.time() < end:
        remaining = max(0.01, end - time.time())
        msg = bus.recv(timeout=min(0.2, remaining))
        if msg is None:
            continue
        if getattr(msg, "is_error_frame", False):
            continue
        if int(getattr(msg, "arbitration_id", 0)) != ECU_ID:
            continue
        return bytes(msg.data)
    return b""


def _wait_ack(bus, expect_addr: int, timeout_s: float, log: LogFn) -> None:
    raw = _raw_recv(bus, timeout_s)
    ok, addr, why = parse_ack(raw)
    if not ok:
        raise WriteBlocked(f"SCPB ack failed at 0x{expect_addr:X}: {why or 'timeout'}")
    if addr != expect_addr:
        log(f"  ack addr 0x{addr:X} (expected 0x{expect_addr:X})")


def chunk_host_s() -> float:
    """Host-side $6C budget: send every frame, then one SCPB ack.

    Do not recv() per frame. A 15 ms timeout × 512 frames is ~8 s of
    dead wait on an ACK that only arrives after the last store.
    """
    frames = CHUNK // 8
    bursts = frames // BURST_EVERY
    return CMD_GAP_S + frames * FRAME_GAP_S + bursts * BURST_GAP_S


def _assert_chunk_addr(addr: int) -> None:
    """2026-12-28: last line of defence under every $6C.

    The dest tables keep 0x1F000 out. This keeps it out when a caller
    reaches program_4k or program_payload directly.
    """
    a = int(addr)
    in_flash = 0 <= a and a + CHUNK <= FLASH_SIZE
    in_shadow = SHADOW_BASE <= a and a + CHUNK <= SHADOW_BASE + SHADOW_SIZE
    if a % CHUNK or not (in_flash or in_shadow):
        raise WriteBlocked(f"Refused $6C address 0x{a:X}.")
    for lo, n in NEVER_PROGRAM:
        if lo < a + CHUNK and a < lo + n:
            raise WriteBlocked(f"Refused $6C 0x{a:X}: 0x{lo:X} is never programmed.")


def program_4k(bus, addr: int, chunk: bytes, log: LogFn) -> None:
    """$6C 4 KiB: send every data frame, then one SCPB ack."""
    if len(chunk) != CHUNK:
        raise WriteBlocked(f"chunk {len(chunk)} != {CHUNK}")
    _assert_chunk_addr(addr)
    _raw_send(bus, _sf(bytes([0x6C]) + addr.to_bytes(4, "big")))
    time.sleep(CMD_GAP_S)
    for i in range(0, CHUNK, 8):
        _raw_send(bus, chunk[i : i + 8])
        time.sleep(FRAME_GAP_S)
        if ((i // 8) % BURST_EVERY) == BURST_EVERY - 1:
            time.sleep(BURST_GAP_S)
    _wait_ack(bus, addr, PROGRAM_ACK_TIMEOUT_S, log)


def erase_dest(bus, addr: int, log: LogFn, timeout_s: float = 60.0) -> None:
    # 2026-12-28: $6B goes only to the first address of a listed dest.
    known_dest(int(addr))
    _raw_send(bus, _sf(bytes([0x6B]) + addr.to_bytes(4, "big")))
    _wait_ack(bus, addr, timeout_s, log)


def _skip_ranges(lo: int, hi: int) -> tuple[tuple[int, int], ...]:
    """W1 $23 can read …F800 (dest-2+). Only skip 8 B ECC holes."""
    rows: list[tuple[int, int]] = []
    for elo, en in ECC_HOLES:
        if lo <= elo < hi:
            rows.append((elo, en))
    return tuple(sorted(rows))


def _in_skip(addr: int, ranges: tuple[tuple[int, int], ...]) -> int:
    """Return skip-to address if addr is inside a hole, else 0."""
    for a, n in ranges:
        if a <= addr < a + n:
            return a + n
    return 0


def _read_mem_dest(ext, dest: Dest) -> bytes:
    """Preread/verify dest. Skip the 8-byte ECC holes (fill 0xFF). Read …F800 tails."""
    lo, hi = dest.addr, dest.addr + dest.size
    holes = _skip_ranges(lo, hi)
    out = bytearray(b"\xff" * dest.size)
    pos = lo
    while pos < hi:
        nxt = _in_skip(pos, holes)
        if nxt:
            pos = min(nxt, hi)
            continue
        take = min(READ_N, hi - pos)
        for a, n in holes:
            if pos < a < pos + take:
                take = a - pos
        if take <= 0:
            break
        chunk = _read_mem(ext, pos, take)
        if len(chunk) != take:
            return bytes(out[: pos - lo])
        off = pos - lo
        out[off : off + take] = chunk
        pos += take
    return bytes(out)


def _payload_cmp(got: bytes, want: bytes, dest: Dest) -> bool:
    if len(got) != len(want) or len(got) != dest.size:
        return False
    g = bytearray(got)
    w = bytearray(want)
    for a, n in _skip_ranges(dest.addr, dest.addr + dest.size):
        off = a - dest.addr
        g[off : off + n] = b"\x00" * n
        w[off : off + n] = b"\x00" * n
    return bytes(g) == bytes(w)


def _read_mem(ext, addr: int, n: int) -> bytes:
    try:
        ext.uds.stack.reset()
    except Exception:
        pass
    try:
        ext.uds.drain_rx(0.05)
    except Exception:
        pass
    out = bytearray()
    left = n
    cur = addr
    while left > 0:
        take = min(left, READ_N)
        ok, data = ext.uds.uds_read_memory_block(cur, take, timeout_s=15.0)
        if not ok or len(data) != take:
            return bytes(out)
        out += data
        cur += take
        left -= take
        time.sleep(0.005)
    return bytes(out)


def _read_again(read: Callable[[], bytes], n: int) -> bytes:
    """2026-12-28 (review): one more try when a verify read is short.

    One lost frame used to end the job with this dest on the new image and
    the others rolled back, or with a good boot tile called unproven.
    """
    out = read()
    return out if len(out) == n else read()


def program_payload(bus, dest: Dest, payload: bytes, log: LogFn) -> None:
    dest = known_dest(dest)  # 2026-12-28: listed dests only
    if len(payload) != dest.size:
        raise WriteBlocked(f"{dest.name} payload {len(payload)} != {dest.size}")
    for off in range(0, dest.size, CHUNK):
        chunk = payload[off : off + CHUNK]
        if len(chunk) != CHUNK:
            raise WriteBlocked(f"short chunk at 0x{dest.addr + off:X}")
        program_4k(bus, dest.addr + off, chunk, log)


def _erase_timeout(dest: Dest) -> float:
    if dest.dual_module:
        return 180.0
    if dest.size >= 0x40000:
        return 120.0
    return 60.0


def rollback_committed_dests(bus, items: list, ext, log: LogFn) -> tuple[int, int]:
    """Erase+program preread for dests already dump-matched in this job.

    Returns (restored, skipped). Skipped means mixed flash may remain —
    re-run the same Write entire/calibration job after B+ cycle to heal.
    """
    if not items:
        return 0, 0
    log(
        f"rolling back {len(items)} dest(s) already programmed — "
        "a mixed OS/HAS image can be a no-start"
    )
    restored = 0
    for dest, blob in reversed(list(items)):
        # 2026-12-28: an address was looked up in the non-clone list only,
        # so a clone dest given as a number raised out of the rollback and
        # skipped everything after it, the reset included. Any listed dest
        # is found now, by address and preread length.
        try:
            if isinstance(dest, Dest):
                dest = known_dest(dest)
            else:
                dest = known_dest(dest, len(blob) if blob else None)
        except WriteBlocked as exc:
            log(f"rollback skip: {exc}")
            return restored, len(items) - restored
        if not blob or len(blob) != dest.size:
            log(f"rollback skip {dest.name}: no preread")
            return restored, len(items) - restored
        try:
            if ext is None or not ext.is_kernel_alive(0.5):
                log(f"rollback {dest.name} skipped. {_hung_text()}")
                return restored, len(items) - restored
            log(f"rollback {dest.name} from preread")
            restore_preread(bus, dest, blob, "erase_then_program", ext, log)
            restored += 1
        except Exception as exc:
            log(f"rollback {dest.name} failed: {exc}")
            return restored, len(items) - restored
    return restored, 0


def _rollback_note(restored: int, skipped: int, had_committed: bool) -> str:
    if not had_committed:
        return ""
    note = boot_unsafe_note()
    if skipped and note:
        # 2026-12-28 (review): the text below says "power-cycle".
        return f" Rolled back {restored} dest(s); {skipped} still on the new image.{note}"
    if skipped:
        return (
            f" Rolled back {restored} dest(s); {skipped} still on the new image. "
            "Mixed cal/OS/HAS can be a no-start. Power-cycle B+ 8–10 s, then run "
            "Write entire (or Write calibration) again with the same image to repair."
        )
    return f" Rolled back {restored} dest(s) already written."


def reset_to_stock_best_effort(bus, log: LogFn) -> None:
    """$11 from a live W1. Used when a multi-dest job aborts with the helper still up."""
    if bus is None:
        return
    # 2026-12-28: a reset with an erased boot tile is the end of the module.
    note = boot_unsafe_note()
    if note:
        log(note.strip())
        return
    try:
        _raw_send(bus, _sf(bytes([0x11, 0x01])))
        time.sleep(2.0)
        _job_state(bus).pop("family", None)
    except Exception as exc:
        log(f"reset: {exc}")


def _try_reset_to_stock(ext, bus, log: LogFn) -> None:
    alive = False
    if ext is not None:
        try:
            alive = bool(ext.is_kernel_alive(0.5))
        except Exception:
            alive = False
    # 2026-12-28: the tool used to reset the module right after logging
    # "do not key-off" for a boot tile it could not put back.
    note = boot_unsafe_note()
    if note:
        log(note.strip())
        return
    if not kernel_reset_allowed(alive):
        log(HUNG_KERNEL_MSG)
        return
    try:
        _raw_send(bus, _sf(bytes([0x11, 0x01])))
        time.sleep(2.0)
        _job_state(bus).pop("family", None)
        _job_state(bus).pop("boot_same", None)
    except Exception as exc:
        log(f"reset: {exc}")
    if ext is not None:
        try:
            ext.recover_to_stock()
        except Exception as exc:
            log(f"recover: {exc}")


def clone_preflight(
    ext,
    plan: "WritePlan",
    dests: tuple[Dest, ...],
    log: LogFn,
    image_path: Path | None = None,
) -> bool:
    """Refuse a clone at dest 1 when a later dest is certain to be refused.

    2026-12-28: a refusal at a later dest rolls back every dest already
    written, which is more erases for nothing. Two cheap reads find the two
    refusals this pass added before the first erase of the job:
      - a dest longer than its erased block (the 60 KiB VIN dest): read the
        part that is not erased and run the same check the dest runs.
      - a skip-tail image: read 64 bytes before each blank tail, and the
        boot block when it is in the list. True is returned when all of it
        equals the image: only then may a dest use the module's own tails.
    """
    image = plan.image
    for d in dests:
        if d.addr == SHADOW_DEST.addr:
            continue
        base, span = erase_span(d.addr)
        if base == d.addr and d.size > span:
            lo, n = base + span, d.size - span
            live = _read_mem(ext, lo, n)
            if len(live) != n:
                raise WriteBlocked(
                    f"{d.name}: could not read 0x{lo:X}–0x{lo + n - 1:X} before the "
                    "first erase. Nothing was erased."
                )
            blank = b"\xff" * 8
            for off in range(0, n, 8):
                word = live[off : off + 8]
                if word != blank and word != image[lo + off : lo + off + 8]:
                    raise WriteBlocked(
                        f"{d.name}: the helper erases only 0x{base:X}–0x{base + span - 1:X} "
                        f"of this dest. The module holds data at 0x{lo + off:X} that "
                        "differs from the image and would be programmed over without "
                        "an erase. Nothing was erased."
                    )
    if not plan.skip_tail:
        return False
    overlay = find_skip_tail_overlay(image, image_path)
    ov_boot = bool(overlay) and _windows_equal(image, overlay, 0, BOOT_END)
    ov_os = bool(overlay) and _windows_equal(image, overlay, 0xC0000, FLASH_SIZE)
    first_other = -1
    unfilled: list[tuple[Dest, int]] = []
    if any(d.addr < BOOT_END for d in dests):
        if _read_mem(ext, 0, SKIP_TAIL_OFF) != image[:SKIP_TAIL_OFF]:
            first_other = 0
    for d in dests:
        if d.addr == SHADOW_DEST.addr:
            continue
        for tail in skip_tail_windows(d.addr, d.addr + d.size):
            if tail == MUTE_SKIP_TAIL:
                continue
            if not _tail_is_reader_hole(bytes(image[tail : tail + SKIP_TAIL_SIZE]), tail):
                continue
            ctx = _tail_context(image[d.addr : d.addr + d.size], d, tail)
            if ctx != b"\xff" * len(ctx) and first_other < 0:
                if _read_mem(ext, tail - 64, 64) != ctx[-64:]:
                    first_other = tail
            ov = overlay[tail : tail + SKIP_TAIL_SIZE] if overlay else b""
            ov_data = bool(ov) and not _tail_is_reader_hole(ov, tail)
            if tail < BOOT_END:
                usable = ov_boot
            else:
                usable = ov_data or (
                    ov_os and overlay[max(d.addr, tail - SKIP_TAIL_OFF) : tail] == ctx
                )
            if not usable:
                unfilled.append((d, tail))
    if first_other >= 0 and unfilled:
        raise WriteBlocked(_no_tail_source_text(*unfilled[0]))
    log("clone preflight: skip-tail sources found for every dest")
    return first_other < 0


def _boot_matches_image(ext, plan: "WritePlan", log: LogFn) -> bool:
    """Read the boot block through the helper and compare it with the image.

    Used only by the EARLY bench clone. Reads, never writes. In a skip-tail
    image the last 2 KiB of boot is blank in the file and is not compared.
    """
    want = bytes(plan.image[:BOOT_END])
    got = _read_mem(ext, 0, BOOT_END)
    if len(got) != BOOT_END:
        log(f"boot compare: $23 returned {len(got)} B of {BOOT_END}")
        return False
    end = BOOT_END
    if plan.skip_tail and want[SKIP_TAIL_OFF:] == b"\xff" * SKIP_TAIL_SIZE:
        end = SKIP_TAIL_OFF
    same = got[:end] == want[:end]
    log(
        "boot compare: module boot block "
        + ("equals the image (not written)" if same else "differs from the image")
    )
    return same


def execute_write(
    *args,
    image: bytes | None = None,
    path: str | Path | None = None,
    spec: dict | None = None,
    bitrate: int = 500_000,
    variant: str = "early",
    seed_len: int = 0,
    dest: Dest | int | None = None,
    reuse_kernel: bool = False,
    reset: bool = True,
    allow_image_mismatch: bool = False,
    rollback: list | None = None,
    log: LogFn | None = None,
    progress: Callable[[dict], None] | None = None,
    stop_check: Callable[[], bool] | None = None,
    bus=None,
    **_kwargs,
) -> WriteOutcome:
    """Program exactly one dest. reuse_kernel keeps W1 for dest 2+ of this job."""
    _log = log or (lambda _m: None)
    stop = stop_check or (lambda: False)
    spec = spec or {}
    if args and image is None and path is None:
        first = args[0]
        if isinstance(first, (bytes, bytearray)):
            image = bytes(first)
        else:
            path = first

    clone = bool(_kwargs.get("clone"))
    restamp = bool(_kwargs.get("restamp"))
    late_hint = bool(_kwargs.get("late"))
    if dest is None:
        raise WriteBlocked("One dest per kernel.")
    if reuse_kernel and not ALLOW_REUSE_KERNEL:
        raise WriteBlocked(
            "One dest per kernel. Dest 2+ reuse is not dump-matched."
        )
    chosen = dest_by_addr(dest, clone=clone, late=late_hint)
    if chosen.dual_module and not HAS_PUBLIC_GO:
        raise WriteBlocked(
            f"{chosen.name} refused: HAS_PUBLIC_GO is off. Dual-module HAS "
            "is gated separately from LAS/MAS."
        )

    if image is None:
        if not path:
            raise WriteBlocked("No write image.")
        raw = Path(path).read_bytes()
    else:
        raw = image

    if restamp:
        from scantool_public.features.cal_cs import restamp_calibration_image

        raw, notes = restamp_calibration_image(raw)
        for note in notes:
            _log(note)

    plan = plan_write(
        raw,
        dest=chosen,
        variant=variant,
        seed_len=seed_len,
        clone=clone,
        shadow=bytes(_kwargs.get("shadow") or b""),
        late=late_hint if clone else None,
    )
    if len(plan.dests) != 1:
        raise WriteBlocked("One dest per kernel.")
    dest = plan.dests[0]
    if not write_kernel_present():
        raise WriteBlocked(f"Write kernel missing: {WRITE_KERNEL}")
    if not write_kernel_is_shipped_build():
        # 2026-12-28: only the pinned helper build is ever uploaded.
        raise WriteBlocked(
            f"Write kernel {WRITE_KERNEL.name} is not the shipped build. Not uploaded."
        )

    from scantool_public.transport.adapter import open_raw_bus
    from scantool_public.transport.catalog import supports_e92_read as _raw_ok

    if spec and not _raw_ok(spec):
        raise WriteBlocked("E92 write needs a raw CAN adapter.")

    add_vendor_to_path()
    from ecu_bin_extractor import E92BinExtractor, E92Variant  # type: ignore

    ensure_user_dirs()
    own_bus = bus is None
    ext = None
    erased = False
    blank_ok = False
    verified = False
    dirty = False
    allow_restore = True
    stale_helper = False
    preread = b""
    done = 0
    try:
        def restore_after_fault() -> None:
            # AND-only NOR cannot overlay. Dirty dests re-erase before preread $6C.
            plan = abort_restore_plan(
                erased=erased,
                dirty=dirty,
                blank_ok=blank_ok,
                verified=verified,
                has_preread=bool(preread),
                allow_restore=allow_restore,
            )
            if plan not in ("erase_then_program", "program"):
                if erased and dirty and not verified and not allow_restore:
                    _log(
                        f"{dest.name} not restored: $23 unusable after fault. "
                        "Dest may match neither image. Power-cycle B+ if the helper is silent."
                    )
                return
            try:
                if ext is None or not ext.is_kernel_alive(0.5):
                    _log(
                        f"{dest.name} abort restore skipped (kernel not alive). {_hung_text()}"
                    )
                    return
                _log(f"{dest.name} abort restore plan={plan}")
                restore_preread(bus, dest, preread, plan, ext, _log)
                _clear_boot_unsafe(dest)
            except Exception as rec:
                _log(
                    f"abort restore failed — {dest.name} may be blank. "
                    f"Do not key-off. {rec}"
                )

        if bus is None:
            bus = open_raw_bus(spec, bitrate)
        ext = E92BinExtractor(
            bus,
            log=_log,
            detail_log=_log,
            variant=E92Variant.LATE if plan.variant == "late" else E92Variant.EARLY,
            stop_check=stop,
            kernel_path=WRITE_KERNEL,
        )
        def tick(text: str, pct: int | None = None, **extra) -> None:
            if progress:
                payload = {"dest": dest.name, "text": text, **extra}
                if pct is not None:
                    payload["pct"] = pct
                progress(payload)

        alive = False
        try:
            alive = bool(ext.is_kernel_alive(0.5))
        except Exception:
            alive = False
        if alive and not reuse_kernel:
            # 2026-12-28 (review): this refusal used to end in a reset. The
            # helper may be there because the last job stopped with a boot
            # tile erased, and then the reset is the end of the module.
            stale_helper = True
            if boot_unsafe_note():
                raise WriteBlocked("A kernel is already in SRAM.")
            raise WriteBlocked(
                "A kernel is already in SRAM. If the last write stopped inside a "
                "boot tile, do not power off and get help. Otherwise power-cycle "
                "B+ 8–10 s and wait for stock VIN."
            )
        job = _job_state(bus)
        fresh = not (alive and reuse_kernel)
        if alive and reuse_kernel:
            _log(f"reusing live write kernel for {dest.name}")
            tick(f"Reusing write kernel for {dest.name}", 3)
        else:
            vin, osid = ext.probe_identity()
            _log(f"identity VIN={vin or '—'}  CAL={osid or '—'}")
            tick(f"Identity VIN={vin or '—'}  CAL={osid or '—'}", 1)
            if _unsupported_write_target(plan.variant, vin or ""):
                raise WriteBlocked("Write refused for this module.")
            warns = image_ecu_warnings(plan.image, vin or "", osid or "")
            for w in warns:
                _log(f"image check: {w}")
            if warns and not allow_image_mismatch:
                raise WriteBlocked("Image does not match this ECU. " + " ".join(warns))
            _battery_gate(ext, _log)
            tick(f"Uploading write kernel for {dest.name}", 3)
            job.pop("family", None)
            job.pop("boot_same", None)
            job.pop("module_same", None)
            if not ext.upload_kernel(require_early=False):
                raise WriteBlocked("Write kernel did not start.")
            job["family"] = _module_family(ext)
            if vin or osid:
                # The module ran its own software just now, so its boot is good.
                _BOOT_UNPROVEN.clear()
        if _unsupported_write_target(plan.variant, getattr(ext, "_cached_vin", "") or ""):
            raise WriteBlocked("Write refused for this module.")
        # 2026-12-28: the family that picks the dest list came from the
        # caller only (the GUI derives it from the VIN model year, and
        # always passes variant "early"). It is checked here against what
        # the module's own security seed said at upload: 2 bytes is EARLY,
        # 5 bytes is LATE. A LATE list (boot and low flash) never runs on a
        # module that answered as EARLY, and the two GO switches now mean
        # the module, not the caller's word.
        family = str(job.get("family") or "")
        if family == "early" and not EARLY_WRITE_GO:
            raise WriteBlocked("EARLY write is not enabled.")
        if family == "late" and not LATE_WRITE_GO:
            raise WriteBlocked("LATE write is not enabled.")
        if clone and late_hint and LATE_FULLCHIP_GO and family != "late":
            raise WriteBlocked(
                "LATE clone refused: this module did not answer as LATE "
                f"(security family: {family or 'not established'}). "
                "The LATE dest list writes boot. Nothing was erased."
            )
        if clone and not late_hint and EARLY_FULL_CLONE_GO:
            if family != "early":
                raise WriteBlocked(
                    "EARLY bench clone refused: this module did not answer as "
                    f"EARLY (security family: {family or 'not established'}). "
                    "Nothing was erased."
                )
            if fresh:
                job["boot_same"] = _boot_matches_image(ext, plan, _log)
            if not job.get("boot_same"):
                raise WriteBlocked(
                    "EARLY bench clone refused: the boot block on this module "
                    "is not the boot block in the image, and this tool does "
                    "not write the EARLY boot block. Nothing was erased."
                )
        if fresh and clone:
            job["module_same"] = clone_preflight(
                ext,
                plan,
                clone_dests(late=late_hint, shadow=False),
                _log,
                Path(path) if path else None,
            )
        plan.module_same = bool(clone and job.get("module_same"))
        if stop():
            raise WriteBlocked("Write cancelled.")

        guards: dict[str, bytes] = {}
        for name, addr, n in neighbor_probes(dest):
            shot = _read_mem(ext, addr, n)
            if len(shot) != n:
                raise WriteBlocked(f"{dest.name} guard {name} $23 got {len(shot)}")
            guards[name] = shot

        tick(f"Reading live {dest.name} before erase", 8)
        _log(f"preread {dest.name} @ 0x{dest.addr:X} ({dest.size // 1024} KiB)")
        preread = _read_mem_dest(ext, dest)
        if len(preread) != dest.size:
            raise WriteBlocked(f"{dest.name} preread {len(preread)} B — abort without erase")
        if dest.addr <= MAS_55AA_OFF < dest.addr + dest.size:
            buf = bytearray(preread)
            off = MAS_55AA_OFF - dest.addr
            buf[off : off + 2] = MAS_55AA
            preread = bytes(buf)

        # 2026-12-28: everything that can refuse runs before $6B. The
        # payload used to be built after the erase.
        payload = build_payload(
            plan,
            dest,
            preread,
            _log,
            clone=clone,
            image_path=Path(path) if path else None,
        )
        bad = overprogram_conflict(dest, preread, payload)
        if bad is not None:
            base, span = erase_span(dest.addr)
            raise WriteBlocked(
                f"{dest.name}: the helper erases only 0x{base:X}–0x{base + span - 1:X} "
                f"of this dest. The module holds data at 0x{bad:X} that differs "
                "from the image and would be programmed over without an erase. "
                "Nothing was erased."
            )

        tick(f"Erasing {dest.name} @ 0x{dest.addr:X}", 12)
        _log(f"erase {dest.name}")
        # A boot tile counts as not proven from the moment $6B is sent.
        _mark_boot_unsafe(dest)
        erase_dest(bus, dest.addr, _log, timeout_s=_erase_timeout(dest))
        erased = True
        time.sleep(0.4)

        blank_ok = True
        for addr in blank_probe_addrs(dest):
            shot = _read_mem(ext, addr, 16)
            if len(shot) != 16:
                shot = _read_mem(ext, addr, 16)
            if len(shot) != 16:
                blank_ok = False
                allow_restore = False
                raise WriteBlocked(
                    f"{dest.name} blank probe $23 got {len(shot)} B @ 0x{addr:X} — "
                    "dest state unknown, refusing $6C"
                )
            if shot != b"\xff" * 16:
                blank_ok = False
                _log(f"  blank fail @ 0x{addr:X} {shot.hex() if shot else 'empty'}")

        held = True
        for name, addr, n in neighbor_probes(dest):
            now = _read_mem(ext, addr, n)
            if now != guards[name]:
                held = False
                _log(f"  neighbor {name} changed")

        action = after_erase_decision(
            dest=dest,
            blank_ok=blank_ok,
            neighbors_ok=held,
            stop=stop(),
        )
        if action == "abort_no_program":
            raise WriteBlocked(
                f"{dest.name} did not blank after $6B — refusing $6C"
            )
        if action == "restore_then_abort":
            _log(f"$6C {dest.name} from preread before abort")
            dirty = True
            program_payload(bus, dest, preread, _log)
            # 2026-12-28: read it back before calling it restored.
            if dest.size <= 0x20000:
                back = _read_again(lambda: _read_mem_dest(ext, dest), dest.size)
                if not _payload_cmp(back, preread, dest):
                    raise WriteBlocked(f"{dest.name} preread restore did not read back")
            verified = True
            _clear_boot_unsafe(dest)
            why = "cancelled" if stop() else "neighbor $23 changed after erase"
            raise WriteBlocked(f"{dest.name} restored from preread ({why})")

        total = dest.size
        written = 0
        dirty = True
        for off in range(0, dest.size, CHUNK):
            # Mid-dest cancel still finishes the tile — never leave a blank tail.
            addr = dest.addr + off
            chunk = payload[off : off + CHUNK]
            program_4k(bus, addr, chunk, _log)
            written += CHUNK
            inner = int(written * 100 / total) if total else 0
            tick(
                f"Programming {dest.name}  0x{addr:X}",
                15 + int(inner * 0.75),
                addr=addr,
                dest=dest.name,
                bytes=written,
                total=total,
                inner_pct=inner,
            )
        tick(f"Verifying {dest.name} (programmed NOR, not transfer ACK)", 92)
        # LAS 128 KiB: full dump-match (dest-2+ metal 2026-09-13). Larger
        # dests: 4 KiB head/tail + probes so write-entire stays < ~15 min.
        if dest.size <= 0x20000:
            dump = _read_again(lambda: _read_mem_dest(ext, dest), dest.size)
            if len(dump) != dest.size:
                allow_restore = False
                _log(
                    f"{dest.name} post-read {len(dump)} B of {dest.size} — $23 incomplete. "
                    "Not restoring: NOR may already hold the image. "
                    "Power-cycle B+ if the helper is silent."
                )
                raise WriteBlocked(
                    f"{dest.name} post-read {len(dump)} B of {dest.size} — verify incomplete"
                )
            if not _payload_cmp(dump, payload, dest):
                _log(
                    f"{dest.name} dump-match failed — erase then restore preread (AND-only NOR)"
                )
                raise WriteBlocked(f"{dest.name} post dump-match failed")
            mark_src = dump
        else:
            head = _read_again(lambda: _read_mem(ext, dest.addr, CHUNK), CHUNK)
            tail = _read_again(
                lambda: _read_mem(ext, dest.addr + dest.size - CHUNK, CHUNK), CHUNK
            )
            # 2026-12-28: a read that came back short is not a mismatch. It
            # used to start an erase and restore of a dest that may hold the
            # whole image, with a $23 that had just stopped working. Same
            # rule as the full dump-match above: do not touch it.
            if len(head) != CHUNK or len(tail) != CHUNK:
                allow_restore = False
                _log(
                    f"{dest.name} verify read {len(head)}+{len(tail)} B of "
                    f"{CHUNK}+{CHUNK} — $23 incomplete. Not restoring: NOR may "
                    "already hold the image. Power-cycle B+ if the helper is silent."
                )
                raise WriteBlocked(f"{dest.name} verify incomplete ($23 came back short). This dest was left as programmed.")
            if head != payload[:CHUNK] or tail != payload[-CHUNK:]:
                raise WriteBlocked(f"{dest.name} head/tail $23 mismatch")
            for addr in blank_probe_addrs(dest):
                off = addr - dest.addr
                shot = _read_again(lambda a=addr: _read_mem(ext, a, 16), 16)
                if len(shot) != 16:
                    allow_restore = False
                    raise WriteBlocked(
                        f"{dest.name} verify incomplete ($23 came back short @ 0x{addr:X}). "
                        "This dest was left as programmed."
                    )
                if shot != payload[off : off + 16]:
                    raise WriteBlocked(f"{dest.name} probe $23 mismatch @ 0x{addr:X}")
            mark_src = payload
            _log(f"{dest.name} fast verify (4 KiB head/tail + probes)")
        if dest.addr <= MAS_55AA_OFF < dest.addr + dest.size:
            live_mark = _read_mem(ext, MAS_55AA_OFF, 2)
            mark = live_mark if len(live_mark) == 2 else mark_src[
                MAS_55AA_OFF - dest.addr : MAS_55AA_OFF - dest.addr + 2
            ]
            if mark != MAS_55AA:
                _log(
                    f"{dest.name} lost 55AA at 0xBFFF8 ({mark.hex()}) — "
                    "erase then restore preread (AND-only NOR)"
                )
                raise WriteBlocked(f"{dest.name} lost 55AA at 0xBFFF8 ({mark.hex()})")
        verified = True
        _clear_boot_unsafe(dest)
        done = 1
        _log(f"programmed {dest.name}")

        if reset:
            tick(f"Resetting {dest.name} to stock OS", 98)
            _log("reset to stock OS")
            _try_reset_to_stock(ext, bus, _log)
        else:
            _log(f"{dest.name} done — write kernel stays resident")
        tick(f"Finished {dest.name}", 100)
        note = ""
        if path:
            note = str(path)
        elif WRITES_DIR:
            note = str(WRITES_DIR)
        return WriteOutcome(
            ok=True, dests_done=done, path=note, preread=preread, dest=dest
        )
    except WriteBlocked as exc:
        restore_after_fault()
        n_ok, n_skip = rollback_committed_dests(bus, list(rollback or ()), ext, _log)
        if not stale_helper:
            _try_reset_to_stock(ext, bus, _log)
        extra = _rollback_note(n_ok, n_skip, bool(rollback))
        if boot_unsafe_note() not in extra:
            extra += boot_unsafe_note()
        if extra:
            raise WriteBlocked(f"{exc}{extra}") from exc
        raise
    except Exception as exc:
        restore_after_fault()
        n_ok, n_skip = rollback_committed_dests(bus, list(rollback or ()), ext, _log)
        if not stale_helper:
            _try_reset_to_stock(ext, bus, _log)
        extra = _rollback_note(n_ok, n_skip, bool(rollback))
        if boot_unsafe_note() not in extra:
            extra += boot_unsafe_note()
        raise WriteBlocked(f"{type(exc).__name__}: {exc}{extra}") from exc
    finally:
        if own_bus and bus is not None:
            try:
                bus.shutdown()
            except Exception:
                pass
