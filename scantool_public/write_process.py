"""The write runs in a process of its own. This file starts it, follows it, and is its entry.

2026-12-31, on a bench module: the window's process was ended during a write
(launch_guard.py says by whom). The write ended with it. So the window no longer does
the writing. It starts a second process with no window and no Qt, and only
shows what that process reports. If the window goes away, the write goes on to
its end. Started again, sCANtool finds the job and shows it.

One folder per job (Documents\\sCANtool Public\\write_jobs):
  job.json      what to write, and with which adapter
  image.bin     the bytes, copied before the start: nobody can change them under the job
  events.jsonl  one line for every step, appended by the write process only
  cancel        made by the window when Cancel is pressed
  lock, viewer  held while the write process, or a window that shows it, is alive
The write process never waits for the window, and a file it can not write
never stops it.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable

from scantool_public import launch_guard
from scantool_public.paths import LOGS_DIR, ROOT, USER_DOCS
from scantool_public.redact import redact_vins

JOBS_DIR = USER_DOCS / "write_jobs"
SWITCH = "--write-job"
START_TIMEOUT_S = 60.0      # a first start can wait for a virus scan
POLL_S = 0.05

NO_START = "The write process did not start. Nothing was written."
DIED = (
    "The write process stopped without a result{where}. Do NOT power off or key off. "
    "The write helper may still be in the module and a flash block may be half written. "
    "Keep B+ on and get help before doing anything else."
)
OTHER_WINDOW = "A flash write is running in another sCANtool window. Wait for its result."


# ------------------------------------------------------------------ locks
class FileLock:
    """Held by an open file. The system frees it when the process ends, however it ends."""

    def __init__(self, path: Path):
        self._path = path
        self._fh = None

    def acquire(self, wait_s: float = 0.0) -> bool:
        """wait_s: looking whether a lock is held takes it for a moment. Its owner must not give up over that."""
        end = time.monotonic() + wait_s
        while not self._take():
            if time.monotonic() >= end:
                return False
            time.sleep(0.02)
        return True

    def _take(self) -> bool:
        if self._fh is not None:
            return True
        try:
            fh = open(self._path, "a+b")
        except OSError:
            return False
        try:
            if os.name == "nt":
                import msvcrt

                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            fh.close()
            return False
        self._fh = fh
        return True

    def keep(self) -> bool:
        """Take the lock for as long as this process lives."""
        if not self.acquire():
            return False
        _KEPT.append(self)
        return True

    def release(self) -> None:
        fh, self._fh = self._fh, None
        if fh is None:
            return
        try:
            if os.name == "nt":
                import msvcrt

                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
        fh.close()


_KEPT: list[FileLock] = []


def _held(path: Path) -> bool:
    """True when some process holds this lock now."""
    if not path.exists():
        return False
    probe = FileLock(path)
    if probe.acquire():
        probe.release()
        return False
    return True


# ------------------------------------------------------------- window side
def create_job(
    *,
    image: bytes,
    path: str | Path,
    dests: tuple[int, ...],
    spec: dict,
    bitrate: int,
    allow_image_mismatch: bool,
    clone: bool,
    late: bool,
    jobs_dir: Path | None = None,
) -> Path:
    base = Path(jobs_dir or JOBS_DIR)
    base.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    for n in range(100):
        folder = base / (stamp if not n else f"{stamp}-{n}")
        try:
            folder.mkdir()
            break
        except FileExistsError:
            continue
    else:
        raise OSError("no free job folder")
    with open(folder / "image.bin", "wb") as fh:
        fh.write(image)
        fh.flush()
        os.fsync(fh.fileno())
    doc = {
        "image_sha256": hashlib.sha256(image).hexdigest(),
        "path": str(path),
        "dests": [int(d) for d in dests],
        "spec": spec,
        "bitrate": int(bitrate),
        "allow_image_mismatch": bool(allow_image_mismatch),
        "clone": bool(clone),
        "late": bool(late),
    }
    (folder / "job.json").write_text(json.dumps(doc), encoding="utf-8")
    return folder


def worker_command(folder: Path) -> list[str]:
    if getattr(sys, "frozen", False):
        return [sys.executable, SWITCH, str(folder)]
    return [sys.executable, str(ROOT / "scantool_public.py"), SWITCH, str(folder)]


def start_worker(folder: Path) -> subprocess.Popen:
    """Start the write process so that nothing ties it to this one."""
    kw: dict = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
        # A packed program hands its own start-up state to a child. This one starts fresh.
        "env": {**os.environ, "PYINSTALLER_RESET_ENVIRONMENT": "1"},
        "cwd": str(folder.parent),
    }
    cmd = worker_command(folder)
    if os.name != "nt":
        return subprocess.Popen(cmd, start_new_session=True, **kw)
    detached, new_group, breakaway = 0x00000008, 0x00000200, 0x01000000
    try:
        # Out of the job object of whoever started us: that one may end all its members.
        return subprocess.Popen(cmd, creationflags=detached | new_group | breakaway, **kw)
    except OSError:
        # Not allowed to leave. Fine when that job object only counts or limits. When it ends its
        # members, the write process sees that for itself and does not begin.
        return subprocess.Popen(cmd, creationflags=detached | new_group, **kw)


def request_cancel(folder: Path) -> None:
    try:
        (folder / "cancel").touch()
    except OSError:
        pass


def load_job(folder: Path) -> dict:
    return json.loads((folder / "job.json").read_text(encoding="utf-8"))


class _Tail:
    """New complete lines of events.jsonl."""

    def __init__(self, path: Path):
        self._path = path
        self._pos = 0

    def read(self) -> list[dict]:
        try:
            with open(self._path, "rb") as fh:
                fh.seek(self._pos)
                raw = fh.read()
        except OSError:
            return []
        end = raw.rfind(b"\n") + 1
        self._pos += end
        out = []
        for line in raw[:end].splitlines():
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if isinstance(event, dict):
                out.append(event)
        return out


def follow(
    folder: Path,
    on_event: Callable[[dict], None],
    cancelled: Callable[[], bool],
    proc=None,
    start_timeout_s: float = START_TIMEOUT_S,
) -> dict:
    """Report every event until the job has a result. proc: set by the window that started it."""
    tail = _Tail(folder / "events.jsonl")
    started = time.monotonic()
    said_hello = asked = False
    last = ""
    path = ""
    try:
        path = str(load_job(folder).get("path") or "")
    except (OSError, ValueError):
        pass
    while True:
        # Ask first, read after: what it wrote before it ended is then not missed.
        alive = _held(folder / "lock")
        ended = not alive and (proc is None or proc.poll() is not None)
        for event in tail.read():
            said_hello = True
            _mirror_boot(event.get("boot") or {})
            if event.get("kind") == "done":
                return dict(event.get("payload") or {})
            if event.get("kind") == "progress":
                last = str((event.get("info") or {}).get("text") or "")
            on_event(event)
        if ended:
            if said_hello:
                error = DIED.format(where=f" at: {last}" if last else "")
            else:
                error = NO_START
            return {"ok": False, "error": error, "dests_done": 0, "path": path, "no_reconnect": said_hello}
        if not said_hello and not alive and time.monotonic() - started > start_timeout_s:
            # Take its place. With the lock gone it can not begin any more, however late it comes.
            # It stays taken: this process does not start that job again.
            if FileLock(folder / "lock").keep():
                return {"ok": False, "error": NO_START, "dests_done": 0, "path": path}
        if not asked and cancelled():
            request_cancel(folder)
            asked = True
        time.sleep(POLL_S)


def _mirror_boot(boot: dict) -> None:
    """The list of boot blocks that are erased and not proven, as the write process sees it."""
    from scantool_public.features import e92_write

    e92_write._BOOT_UNPROVEN.clear()
    e92_write._BOOT_UNPROVEN.update({int(a): str(name) for a, name in boot.items()})


def unfinished_jobs(jobs_dir: Path | None = None) -> list[Path]:
    """Jobs no window has shown to its end, the oldest first."""
    base = Path(jobs_dir or JOBS_DIR)
    try:
        return sorted(p for p in base.iterdir() if p.is_dir() and (p / "job.json").is_file())
    except OSError:
        return []


def alive(folder: Path) -> bool:
    """The write process of this job runs now."""
    return _held(folder / "lock")


def viewed(folder: Path) -> bool:
    """A window shows this job now."""
    return _held(folder / "viewer")


def running_elsewhere(mine: Path | None = None, jobs_dir: Path | None = None) -> bool:
    """A write process is alive that this window is not showing."""
    return any(p != mine and _held(p / "lock") for p in unfinished_jobs(jobs_dir))


def discard(folder: Path, wait_s: float = 3.0) -> None:
    """The result was shown. Only files this module made are in there."""
    try:
        (folder / "job.json").unlink()      # without it the folder is no job any more, even when the rest stays
    except OSError:
        pass
    end = time.monotonic() + wait_s
    while True:
        # Windows does not remove what the write process still has open. It is about to end.
        shutil.rmtree(folder, ignore_errors=True)
        if not folder.exists() or time.monotonic() >= end:
            return
        time.sleep(0.1)


def sweep(jobs_dir: Path | None = None) -> None:
    """Remove what discard() had to leave behind."""
    base = Path(jobs_dir or JOBS_DIR)
    try:
        left = [p for p in base.iterdir() if (p / "events.jsonl").is_file() and not (p / "job.json").exists()]
    except OSError:
        return
    for folder in left:
        if not _held(folder / "lock"):
            discard(folder, 0.0)


# -------------------------------------------------------------- write side
class _Report:
    """Appends events. A full disk or a locked file must not stop a write."""

    def __init__(self, folder: Path):
        self._events = self._open(folder / "events.jsonl")
        self._log = self._open(LOGS_DIR / time.strftime("e92_write_%Y%m%d-%H%M%S.txt"))

    @staticmethod
    def _open(path: Path):
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            return open(path, "a", encoding="utf-8", newline="\n")
        except OSError:
            return None

    def event(self, kind: str, **data) -> bool:
        try:
            from scantool_public.features import e92_write

            line = json.dumps({"kind": kind, "boot": dict(e92_write._BOOT_UNPROVEN), **data}, default=str)
            if self._events is not None:
                self._events.write(line + "\n")
                self._events.flush()
                return True
        except Exception:
            pass
        return False

    def close(self) -> None:
        for fh in (self._events, self._log):
            try:
                if fh is not None:
                    fh.close()
            except OSError:
                pass

    def note(self, text: str) -> None:
        try:
            if self._log is not None:
                self._log.write(time.strftime("[%H:%M:%S] ") + redact_vins(str(text)) + "\n")
                self._log.flush()
        except Exception:
            pass

    def log(self, text: str) -> None:
        self.note(text)
        self.event("log", text=str(text))

    def activity(self, text: str, pct: int | None = None) -> None:
        self.event("activity", text=text, pct=pct)

    def progress(self, info: dict) -> None:
        self.note(info.get("text") or "")
        self.event("progress", info=info)


def _stay_awake() -> None:
    """Windows must not put the PC to sleep in the middle of a write. Ends with this process."""
    try:
        import ctypes

        ctypes.windll.kernel32.SetThreadExecutionState(0x80000000 | 0x00000001)
    except Exception:
        pass


def worker_main(folder: str | Path) -> int:
    """Entry of the write process. 0 written, 1 not written, 2 this job already has a process or a past."""
    folder = Path(folder)
    lock = FileLock(folder / "lock")
    if not lock.acquire(2.0) or (folder / "events.jsonl").exists():
        return 2        # never write the same job twice
    report = _Report(folder)
    if not report.event("hello", pid=os.getpid()):
        return 2        # a job nobody could ever see the end of is not begun
    result: dict = {"ok": False, "error": NO_START, "dests_done": 0, "path": ""}
    begun = False
    try:
        if launch_guard.ends_with_its_starter():
            raise RuntimeError(launch_guard.TEXT)
        _stay_awake()
        job = load_job(folder)
        result["path"] = str(job["path"])
        image = (folder / "image.bin").read_bytes()
        if hashlib.sha256(image).hexdigest() != job["image_sha256"]:
            raise ValueError("the copy of the image is damaged")
        from scantool_public.features.write_job import run_write_job

        cancel = folder / "cancel"
        begun = True
        result = run_write_job(
            image=image,
            path=job["path"],
            dests=tuple(job["dests"]),
            spec=job["spec"],
            bitrate=job["bitrate"],
            allow_image_mismatch=job["allow_image_mismatch"],
            clone=job["clone"],
            late=job["late"],
            log=report.log,
            activity=report.activity,
            progress=report.progress,
            cancelled=cancel.exists,
        )
    except BaseException as exc:
        # run_write_job reports its own faults. What comes here after it began is an end it did not choose.
        where = DIED.format(where="") if begun else "Nothing was written."
        result = {"ok": False, "error": f"{type(exc).__name__}: {str(exc).rstrip('.')}. {where}", "dests_done": 0,
                  "path": result["path"], "no_reconnect": begun}
    report.note("result: " + ("written" if result.get("ok") else str(result.get("error"))))
    report.event("done", payload=result)
    report.close()
    lock.release()
    return 0 if result.get("ok") else 1


def worker_folder(argv: list[str]) -> str:
    """The job folder when this process was started to write, else ''."""
    return argv[2] if len(argv) >= 3 and argv[1] == SWITCH else ""
