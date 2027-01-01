"""One flash write job, from opening the adapter to closing it. No Qt here.

2026-12-31: this was the middle of Session._do_write, in the window's own
process. When that process ended, the write ended with it, in the middle of
a flash block. It runs in a process of its own now (write_process.py). What
is sent to the module has not changed.
"""

from __future__ import annotations

from pathlib import Path
from typing import Callable

from scantool_public.features.write_gate import WriteBlocked, request_write
from scantool_public.transport.adapter import open_raw_bus


def run_write_job(
    *,
    image: bytes,
    path: str | Path,
    dests: tuple[int, ...],
    spec: dict,
    bitrate: int,
    allow_image_mismatch: bool,
    clone: bool,
    late: bool,
    log: Callable[[str], None],
    activity: Callable[..., None],
    progress: Callable[[dict], None],
    cancelled: Callable[[], bool],
) -> dict:
    """Write every dest in order. Returns the result, never raises.

    image: the bytes to write, read once before the job. path: where they came
    from, for the files that sit next to an image (shadow dump, tail overlay).
    """
    n = len(dests)
    done = 0
    payload: dict = {"ok": False, "error": "", "dests_done": 0, "path": str(path)}
    bus = None
    resident = False
    committed: list = []
    in_dest = False
    try:
        try:
            bus = open_raw_bus(spec, bitrate)
        except Exception as exc:
            # 2026-12-28: an adapter that would not open left the tab with
            # no result and the OBD session closed. Nothing was written.
            raise WriteBlocked(
                f"Could not open the adapter for writing ({type(exc).__name__}: {exc}). "
                "Nothing was written."
            ) from exc
        for i, addr in enumerate(dests):
            if cancelled():
                raise WriteBlocked("Write cancelled.")
            part = i + 1
            last = i + 1 == n

            def prog(info: dict, _i=i, _part=part) -> None:
                inner = int(info.get("pct") or 0)
                overall = int((_i * 100 + inner) / n) if n else inner
                text = str(info.get("text") or info.get("dest") or "")
                line = f"Write {_part}/{n}  {text}".strip()
                progress({**info, "pct": overall, "text": line, "part": _part, "parts": n})
                activity(line, pct=overall)

            activity(f"Write {part}/{n}")
            in_dest = True
            from scantool_public.features.e92_write import find_clone_shadow

            shadow = find_clone_shadow(Path(path)) if clone else None
            out = request_write(
                image=image,
                path=path,
                dest=addr,
                spec=spec,
                bitrate=bitrate,
                variant="early",
                log=log,
                stop_check=cancelled,
                progress=prog,
                bus=bus,
                reuse_kernel=resident,
                reset=last,
                allow_image_mismatch=allow_image_mismatch or clone,
                rollback=committed,
                clone=clone,
                restamp=False,
                late=late,
                shadow=shadow or b"",
            )
            in_dest = False
            done += int(out.dests_done or 0)
            resident = not last
            if out.preread:
                committed.append((out.dest or addr, out.preread))
            payload["path"] = out.path or payload["path"]
        payload["ok"] = True
        payload["dests_done"] = done
    except Exception as exc:
        extra = ""
        if committed and bus is not None and not in_dest:
            from scantool_public.features.e92_write import (
                WRITE_KERNEL,
                _rollback_note,
                add_vendor_to_path,
                reset_to_stock_best_effort,
                rollback_committed_dests,
            )

            log("write stopped — restoring dests already programmed")
            try:
                add_vendor_to_path()
                from ecu_bin_extractor import E92BinExtractor, E92Variant  # type: ignore

                ext = E92BinExtractor(
                    bus,
                    log=log,
                    detail_log=log,
                    variant=E92Variant.EARLY,
                    kernel_path=WRITE_KERNEL,
                )
                n_ok, n_skip = rollback_committed_dests(bus, committed, ext, log)
                extra = _rollback_note(n_ok, n_skip, True)
            except Exception as rec:
                log(f"rollback aborted: {rec}")
                extra = _rollback_note(0, len(committed), True)
            reset_to_stock_best_effort(bus, log)
        text = str(exc) if isinstance(exc, WriteBlocked) else f"{type(exc).__name__}: {exc}"
        payload = {"ok": False, "error": text + extra, "dests_done": done, "path": str(path)}
    finally:
        if bus is not None:
            try:
                bus.shutdown()
            except Exception:
                pass
    return payload
