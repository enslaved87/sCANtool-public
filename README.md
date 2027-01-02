# sCANtool Public

Vehicle scan, identity, datalog, E92 full-read, and EARLY/LATE E92 flash write.

## What it does

- **Scan** — stored / pending / permanent DTCs, MIL + readiness (PID 01),
  Mode 02 freeze frame, multi-ECU (0x7E0–0x7E7), one-page report export
- **Identity** — VIN, split calibration IDs (never a scraped fake OS),
  ECU name, module voltage, RPM
- **Datalog** — pick PIDs, set rate, record CSV, live chart, mark events
- **E92 read** — early and late E92 full 4 MiB flash read using this
  product's own SRAM read kernel (`SCPB-R2e`); the OBD session reconnects
  after the dump. Tails (`…F800`) are read. Only the two 8-byte ECC holes
  (`0x1FFF8`, `0x2FFF8`) stay `0xFF`.
  **Shadow password** reads 16 KiB of shadow flash and shows NVPWD
  (censorship password). Read-only; it does not program NVPWD.
- **Write (EARLY or LATE E92)** — **Write calibration** (LAS
  `0x40000` / `0x60000` + MAS), **Write entire** (cal + OS + HAS), or
  **Clone to this ECU**. **LATE** clone writes the chip except 4 KiB
  at `0x1F000` (left erased FF) and immobilizer/BCM. Shadow/NVPWD is
  cloned when a 16 KiB shadow dump sits next to the image.
  **EARLY** clone is still cal + OS + HAS + VIN page only. The spare
  must already be the same family; it does not need the same OS ID
  or VIN. Advanced mode writes one dest. Dests in one job share the
  write helper and reset to stock when the last dest finishes. Other
  write modes leave VIN on the ECU. Write entire is not atomic. If a later dest
  fails and the helper is still alive, already-written dests are rolled
  back to the pre-write image. If the helper is silent, rollback cannot
  run — B+ off 8–10 s, then run **Write entire** again with the same
  image to heal mixed cal/OS/HAS. Image VIN (`0x100B4`) and live CAL
  are checked before dest 1.
  An older skip-tail dump has blank `…F800` tails. On clone a tail is
  taken from the connected module only if the whole module holds the same
  build, else from a complete same-OS `{OSID}_SKIP_TAILS.bin` beside the
  image. If neither fits, the clone is refused before anything is erased.
  A complete image is written exactly as it is. A battery reading under
  11.0 V refuses the write. Under 12.0 V it warns. A shadow dump is used only when its name
  belongs to the image, or when every shadow dump in the folder is the same.
  `0x1F800` is never programmed.

## What it does not do

Write is refused on serial OBD-only adapters and on the demo adapter.
Read and write kernels are never resident together.

## Run (end user)

The Windows exe is **not** in this git tree. Download the zip from
[Releases](https://github.com/enslaved87/sCANtool-public/releases)
(`sCANtool-windows.zip`), unzip it, and double-click `sCANtool.exe`.
Current release is **v1.0.14** (the checksum option now works on newer operating systems, and a write no longer depends on the window). A full read still keeps `…F800` tails; only the two 8-byte ECC holes stay `FF`.
`LICENSE` is in that folder.

Kvaser / Peak / SLCAN adapters need their vendor driver installed on
the PC. The exe bundles Python and the app libraries; it does not
replace the adapter driver.

Logs, reports, and BIN dumps go to `Documents\sCANtool Public\`.
E92 full-read traces are `Documents\sCANtool Public\logs\e92_read_*.txt`.
The last adapter and bitrate are remembered there in `prefs.json`.

## Run (from source)

```
pip install -r requirements.txt
python scantool_public.py
```

Or double-click `Launch sCANtool Public.bat`.

Use **Demo (no adapter)** to click through the UI without hardware.

### Adapters

Scan / identity / datalog work on USB-CAN and serial OBD adapters
(python-can backends plus the common AT-command serial dongles).

E92 full-read and EARLY/LATE write need **raw CAN + ISO-TP**. Serial OBD-only
adapters cannot upload a kernel.

Hit **Refresh** after plugging a dongle in. Serial ports show twice:
scan/log mode vs raw CAN (SLCAN) so you choose the protocol.

## Hardware

- USB-CAN adapter on HS-CAN (or Demo for UI practice)
- Key ON, engine OFF
- Unplug every other tool from the bus
- Module voltage is read from CAN when the ECM reports it

A full E92 read takes several minutes. Do not key-off until the tool says
the ECM is back on stock OS.

A write can brick the module if power is lost. Confirm all three boxes on
the Write tab. Dests in one job share the write helper; stock OS returns
after the last dest. Power-cycle B+ if the helper is silent.
A hung write helper needs B+ off 8–10 s — software reset does nothing.
Do not key-off until the tool reconnects.

Write calibration is typically a few minutes. Write entire is about
fifteen minutes (one helper, send-all `$6C`). Do not key-off until the
tool says the ECM is back on stock OS.

## Kernels

The read kernel source is `scantool_public/vendor/e92/read_kernel/`.
The write kernel source is `scantool_public/vendor/e92/write_kernel/`.
Shipped blobs are `kernel.bin` and `write_kernel.bin` next to those
trees. Rebuild with PowerPC gcc if you change them:

```
make PREFIX=C:/SysGCC/powerpc-eabi/bin/powerpc-eabi-
```

## Windows exe (maintainers)

```
pip install -r requirements.txt pyinstaller
powershell -ExecutionPolicy Bypass -File packaging/build_windows.ps1
```

Output is `dist/sCANtool/sCANtool.exe` (onedir, Python + Qt + this
app). Zip that folder for a GitHub Release asset. `dist/`, `build/`,
and `release/` are not committed. A packed zip from this tree is
`release/sCANtool-windows.zip`.

## Git

This folder is the public repository root. Commit the Python package,
kernel *source*, and the shipped `kernel.bin` / `write_kernel.bin`.
Do not commit `tests/`, `dist/`, `build/`, `release/`, `outputs/`, or
compiler `.o` / `.elf` / `.map` files.

End users download `sCANtool-windows.zip` from GitHub Releases, not
from a clone. Attach that zip as a Release asset; do not commit it.

## Notes (v1.0.14)

On newer operating systems the checksum option of 1.0.13 and earlier wrote to wrong places in the calibration. If you used Write calibration with it, write your original file again with 1.0.14.

- **A write no longer depends on the window.** It runs in a process of its
  own. If the window closes unexpectedly, the write goes on to its end, and the
  next start of sCANtool shows it. Every write keeps a log in
  `Documents\sCANtool Public\logs` (`e92_write_*.txt`, VIN serials hidden).
  Keep the PC on and the adapter plugged in, as before.
- **Start sCANtool with a double-click in Explorer.** Some command tools and
  script runners end every program they started, without a warning. sCANtool
  notices that now and refuses to read or write an ECU when started that way.

## Notes (v1.0.13)

Late bench module, started from Explorer. Shadow, full read,
calibration write of that module's own image, and a two-pass verification
read all finished with the program still open. The saved file matched the
image from before the write.

- **Read.** A block that could not be read three times was stored as `FF`
  and the file was still called good. Now the read fails, names the
  addresses and keeps the bytes as `.bin.incomplete`. A shadow read with a
  missing block no longer shows a password.
- **Write.** The dest list is held against the module's security seed. If a
  boot block cannot be put back, the tool sends no reset and nothing else to
  that module, and says so. Clone no longer takes another module's shadow
  dump. EARLY clone is still calibration, OS, HAS and VIN page. It is refused
  when the VIN page holds data that the helper cannot erase.
  A write does not start below 11.0 V, and warns below 12.0 V.
- **Scan.** Modules with three or more codes showed none. Codes of other
  modules were listed under Engine. Freeze frame was one byte off. No answer
  was shown as "0 codes, MIL off". All four are fixed.
- **Datalog.** Runs at the rate you set, as far as the vehicle answers, and
  shows the measured rate.
- **Window.** It does not close during a read or a write. Confirm boxes
  default to the harmless button. Values have units, and "not answered" is
  no longer shown as a result.
  On a small or scaled screen the tabs scroll instead of running under the
  taskbar (checked down to 800 x 420).

## Notes (v1.0.12)

- Full read no longer stores `FF` over every `…F800` tail. The kernel is
  asked for those bytes. The 8 bytes at `0x1FFF8` and `0x2FFF8` stay `FF`.
  Proved on the late bench module, then in-car on a late E92 (2026-10-14):
  52 of 64 tails had data, 12 tails were erased `FF` on the chip,
  `skipped_blocks=2`. The early module was checked by running its
  skip-tails image through the same reader.

## Notes (v1.0.11)

- Clone skip-tails: live NOR first; if still `FF`, fill from a same-OS
  `{OSID}_SKIP_TAILS.bin` next to the 4 MiB image (never a different OS).
  Never programs `0x1F800`. A late module: 46 overlay tails grafted
  dump-match; 2 already live (`0xBF800`, `0x11F800`). Stock identity
  read succeeded after the graft.

## Notes (v1.0.10)

- Clone of an SCPB-R2 FULLREAD is allowed: skip-tail `…F800` holes are
  spliced from live NOR. Write calibration/entire still refuse those holes.
- W1 preread/verify does not skip the 2 KiB `…F800` windows (only 8 B ECC
  holes). Skipping them on clone wrote `FF` over live tails.

## Notes (v1.0.9)

- **LATE clone** can program shadow flash / NVPWD (`0xFFC000`, 16 KiB) when
  a 16 KiB `*SHADOW*.bin` sits next to the 4 MiB image. Erasing shadow
  without restore censors the module. Write kernel is 4036 B (shadow dest).
  **EARLY** clone still does not write shadow.

## Notes (v1.0.8)

- **LATE Clone to this ECU** writes sector dests including boot (last),
  VIN tiles, `0x1C000` 12 KiB, `0x20000`, `0x30000`, then cal/OS/HAS.
  `0x1F000` is not programmed (left FF). Immobilizer/BCM is not cloned.
  **EARLY** clone dests are unchanged until EARLY metal repeats those dests.

## Notes (v1.0.7)

- **Clone to this ECU** is not a full-chip copy. A full-chip clone is
  not possible with this write helper (`0x1F000` hangs; boot and
  `0x20000–0x3FFFF` have no proven dest). Clone writes cal, OS, HAS,
  and VIN. Immobilizer/BCM is a different module. The spare must
  already be the same EARLY or LATE family; it does not need the same
  OS ID or VIN. The Write tab states this on-screen and in the confirm
  dialog.

## Notes (v1.0.6)

- **Clone to this ECU** writes cal + OS + HAS + VIN onto a spare of the
  same EARLY/LATE family. Boot and `0x1F000` stay. Immobilizer/BCM
  is not cloned — the spare may not start the vehicle until the BCM is paired.
- Write tab shows image VIN/OS, skip-tail splice note, and time estimate.
  Used by Write calibration only. Before the write, the checksums of every calibration segment listed in the file are recalculated, the Engine segment included. If that is not possible, nothing is written.
  After a successful write the tool reports live VIN / CAL / `$1A C0/C1` / `$09 06`.
- Identity tab shows `$09 06` CVN/CS words (stored, not planted).

## Notes (v1.0.5)

- EARLY and LATE dest-gate are both on (`EARLY_WRITE_GO` / `LATE_WRITE_GO`).
  LATE cal identity **198 s**; LATE write
  entire all dests verified **16 min 27 s** (HAS live `$23` preread). EARLY
  cal **198 s**, write entire **15 min 9 s**.
- SCPB-W1 is the same C90FL helper for both (3948 B). 5-byte algo 146 on LATE.

## Notes (v1.0.4)

- Write `$6C` is send-all, one SCPB dest ack (no per-frame recv). Host
  pacing is 0.5 ms/frame. Write calibration (LAS `0x40000` / `0x60000` +
  MAS) completed in **3 min 18 s** on metal. Write entire (cal + OS MID +
  HAS H0–H5) completed in **15 min 9 s** with all dests verified. The
  previous path was ~90 minutes.
- Dest 2+ keeps one write helper (`reuse_kernel`; `$11` after the last
  dest). The helper zeros LMSR+HSR before each `$6B`/`$6C`. VIN/CAL are
  checked before dest 1. Committed dests roll back if a later dest faults
  and the helper is alive.
- Write kernel pets Book-E TSR + DSPI_D companion in wait loops so the
  flash eMIOS11 ISR is not required to keep the module alive.

## Notes (v1.0.3)

- **Do not use v1.0.2.** The algo-146 AES table is generated from the
  blob in this tree.
- SCPB-R2 skip-tail FULLREADs (`0x11F800` / `0x3FF800` filled `0xFF`) are
  refused. Use a complete 4 MiB dump.

## Notes (v1.0.1)

- Write entire / calibration is dest-by-dest on **one write helper**.
  The helper zeros LMSR+HSR before each `$6B`/`$6C` so leftover select
  bits cannot over-erase neighbors. A mid-job dropout used to leave new
  cal/OS on old HAS with no warning. The tool rolls back dests that
  already dump-matched when the helper is still alive, and tells you to
  re-run the same job after a B+ cycle if it is not.
- Wrong 4 MiB file: image VIN and live CAL are compared before dest 1.
- Startup failures show a dialog (windowed exe has no console).
- Short ISO-TP frames no longer crash scan/identity.

## License

sCANtool Public is free software under the **GNU General Public License
v3.0 or later**. See `LICENSE`.

You may run, share, and modify it. If you distribute this program or a
modified version (including a closed product that includes it), you must
also provide the corresponding source under the same license.

There is **no warranty**. Flash write can brick a module. You assume
that risk. The Windows zip's corresponding source is this repository.
