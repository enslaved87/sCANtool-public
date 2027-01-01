"""The write runs in its own process (2026-12-31). Real processes, a made-up module, no adapter."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from scantool_public import launch_guard
from scantool_public import write_process as wp
from scantool_public.features import e92_write
from scantool_public.features.e92_write import FLASH_SIZE, MAS_55AA, MAS_55AA_OFF, VIN_ADDR, prepare_image

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from test_write_e2e_fake_bus import VIN, _image  # noqa: E402

KVASER = {"kind": "kvaser", "interface": "kvaser", "channel": 0, "raw_can": True}
DESTS = (0x40000, 0x60000)
REAL_JOB_LIMITS = launch_guard._job_limits          # conftest.py replaces it for every test


class Bench:
    def __init__(self, tmp: Path, monkeypatch):
        self.state = tmp / "state"
        self.state.mkdir()
        self.home = tmp / "home"
        self.home.mkdir()
        nor = bytearray(b"\xaa" * FLASH_SIZE)
        nor[VIN_ADDR:VIN_ADDR + 17] = VIN.encode()
        nor[MAS_55AA_OFF:MAS_55AA_OFF + 2] = MAS_55AA
        self.before = bytes(nor)
        (self.state / "nor.bin").write_bytes(nor)
        self.image = bytes(prepare_image(_image()))
        self.image_file = tmp / "image.bin"
        self.image_file.write_bytes(self.image)
        # Documents of this test, for every process it starts
        monkeypatch.setenv("HOME", str(self.home))
        monkeypatch.setenv("USERPROFILE", str(self.home))
        self.jobs = self.home / "Documents" / "sCANtool Public" / "write_jobs"
        monkeypatch.setattr(wp, "JOBS_DIR", self.jobs)
        monkeypatch.setattr(wp, "worker_command", self.command)
        monkeypatch.setattr(e92_write, "_BOOT_UNPROVEN", {})

    def command(self, folder) -> list[str]:
        return [sys.executable, str(HERE / "_write_worker_fake.py"), wp.SWITCH, str(folder), str(self.state)]

    def pace(self, seconds: float) -> None:
        (self.state / "pace").write_text(str(seconds))

    def job(self, dests=DESTS, spec=None, **more) -> Path:
        kw = dict(image=self.image, path=self.image_file, dests=dests, spec=spec or KVASER, bitrate=500_000,
                  allow_image_mismatch=False, clone=False, late=True)
        return wp.create_job(**{**kw, **more})

    def nor(self, lo: int = 0, hi: int = FLASH_SIZE) -> bytes:
        return (self.state / "nor.bin").read_bytes()[lo:hi]

    def written(self) -> bool:
        return self.nor(0x40000, 0x80000) == self.image[0x40000:0x80000]

    def facts(self) -> dict:
        assert wait(lambda: (self.state / "facts.json").exists())
        time.sleep(0.1)
        return json.loads((self.state / "facts.json").read_text())


@pytest.fixture
def bench(tmp_path, monkeypatch):
    return Bench(tmp_path, monkeypatch)


def wait(f, seconds=40.0) -> bool:
    from PySide6.QtWidgets import QApplication

    end = time.monotonic() + seconds
    while time.monotonic() < end:
        QApplication.processEvents()
        if f():
            return True
        time.sleep(0.02)
    return bool(f())


def never() -> bool:
    return False


# ------------------------------------------------------------------ the job
def test_a_write_in_its_own_process_ends_like_one_in_the_window_did(bench):
    folder, events = bench.job(), []
    got = wp.follow(folder, events.append, never, wp.start_worker(folder))
    assert got["ok"] is True and got["dests_done"] == 2, got
    assert bench.written()
    assert bench.nor(0, 0x40000) == bench.before[:0x40000] and bench.nor(0x80000) == bench.before[0x80000:]
    facts = bench.facts()
    assert facts == {"qt": False, "resets": 1, "erases": [0x40000, 0x60000], "code": 0}
    assert [e["kind"] for e in events][0] == "hello"
    pct = [e["info"]["pct"] for e in events if e["kind"] == "progress"]
    assert pct == sorted(pct) and pct[-1] == 100
    log = next((bench.home / "Documents" / "sCANtool Public" / "logs").glob("e92_write_*.txt")).read_text(encoding="utf-8")
    assert "result: written" in log and VIN not in log and VIN[:10] in log


def test_the_window_is_killed_in_the_middle_and_the_write_goes_on_to_its_end(bench, tmp_path):
    """What happened on the bench on 2026-12-31: the window's process was gone half a minute into the write."""
    bench.pace(0.05)
    window = subprocess.Popen([sys.executable, str(HERE / "_write_window_fake.py"), str(bench.image_file), str(bench.state)],
                              stdout=subprocess.PIPE, text=True, env={**os.environ, "QT_QPA_PLATFORM": "offscreen"})
    for line in window.stdout:
        if "0x45000" in line:
            break
    window.kill()
    window.wait()
    assert not bench.written()                                           # it was in the middle
    folder = wp.unfinished_jobs()[0]
    assert wp.alive(folder) and not wp.viewed(folder)
    # The next window finds it, follows it and shows the result.
    events = []
    got = wp.follow(folder, events.append, never)
    assert got["ok"] is True and got["dests_done"] == 2
    assert bench.written() and bench.facts()["resets"] == 1


def test_a_write_that_ended_while_no_window_was_open_is_shown_at_the_next_start(bench, session):
    folder = bench.job()
    assert wp.start_worker(folder).wait(60) == 0
    done, lines = [], []
    session.write_done.connect(done.append)
    session.log_line.connect(lines.append)
    assert session.adopt_write() is True
    assert wait(lambda: done)
    assert done[0]["ok"] is True and done[0]["dests_done"] == 2 and done[0]["reconnected"] is False
    assert any("earlier window" in x for x in lines)
    assert wait(lambda: not wp.unfinished_jobs()) and session.adopt_write() is False


def test_the_write_process_is_killed_and_nobody_talks_to_the_module(bench, session, monkeypatch):
    """Its helper may wait for flash data. It would take an identity request for data."""
    bench.pace(0.05)
    procs, done, talked = [], [], []
    real = wp.start_worker
    monkeypatch.setattr(wp, "start_worker", lambda f: procs.append(real(f)) or procs[-1])
    monkeypatch.setattr(session, "_do_connect", lambda *a: talked.append(a))
    session._last_spec = dict(KVASER)
    session.write_done.connect(done.append)
    session.write_progress.connect(lambda i: "0x45000" in i["text"] and procs[0].kill())
    session.start_write(bench.image_file, DESTS)
    assert wait(lambda: done)
    assert done[0]["ok"] is False and "Do NOT power off" in done[0]["error"] and "0x4" in done[0]["error"]
    assert "Nothing was written" not in done[0]["error"] and not talked


def test_cancel_reaches_the_write_process(bench):
    bench.pace(0.02)
    folder = bench.job()
    seen = []
    got = wp.follow(folder, seen.append, lambda: any("0x42000" in str(e) for e in seen), wp.start_worker(folder))
    assert got["ok"] is False and "cancelled" in got["error"]
    assert bench.nor() == bench.before                                   # the first block was put back


def test_an_adapter_that_will_not_open(bench):
    folder = bench.job(spec={**KVASER, "channel": "busy"})
    got = wp.follow(folder, lambda _e: None, never, wp.start_worker(folder))
    assert got["ok"] is False and "adapter is in use" in got["error"] and "Nothing was written" in got["error"]
    assert not got.get("no_reconnect") and bench.nor() == bench.before


def test_the_image_is_the_one_from_the_start(bench):
    folder = bench.job()
    bench.image_file.write_bytes(b"\x00" * FLASH_SIZE)                   # saved over while the write runs
    assert wp.follow(folder, lambda _e: None, never, wp.start_worker(folder))["ok"] and bench.written()
    folder = bench.job()
    (folder / "image.bin").write_bytes(bench.image[:-1] + b"\x00")
    got = wp.follow(folder, lambda _e: None, never, wp.start_worker(folder))
    assert got["ok"] is False and "damaged" in got["error"] and "Nothing was written" in got["error"]


# ------------------------------------------------------------- once, and only once
def test_a_job_is_never_written_twice(bench):
    folder = bench.job()
    assert wp.start_worker(folder).wait(60) == 0
    n = (bench.state / "frames.bin").stat().st_size
    assert wp.start_worker(folder).wait(60) == 2
    assert (bench.state / "frames.bin").stat().st_size == n


def test_a_write_process_that_comes_too_late_does_nothing(bench, monkeypatch):
    folder = bench.job()
    sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        got = wp.follow(folder, lambda _e: None, never, sleeper, start_timeout_s=0.3)
    finally:
        sleeper.kill()
    assert got["ok"] is False and got["error"] == wp.NO_START
    assert wp.start_worker(folder).wait(60) == 2
    assert not (bench.state / "frames.bin").exists() or (bench.state / "frames.bin").stat().st_size == 0


def test_looking_at_the_lock_all_the_time_does_not_stop_the_start(bench):
    import threading

    folder, stop = bench.job(), threading.Event()

    def look():
        while not stop.is_set():
            wp.alive(folder)

    t = threading.Thread(target=look)
    t.start()
    try:
        assert wp.follow(folder, lambda _e: None, never, wp.start_worker(folder))["ok"]
    finally:
        stop.set()
        t.join()


def test_a_second_window_keeps_its_hands_off(bench, session):
    bench.pace(0.03)
    folder = bench.job()
    proc = wp.start_worker(folder)
    assert wait(lambda: wp.alive(folder))
    touched, errors = [], []
    session._do_connect = lambda *a: touched.append(a)
    session.error.connect(errors.append)
    session._q.put(("connect", KVASER, 500_000))
    assert wait(lambda: errors) and errors == [wp.OTHER_WINDOW] and not touched
    assert proc.wait(60) == 0


def test_a_full_disk_does_not_stop_a_write(bench, monkeypatch):
    """After the first line every file of the report fails. The write itself must not notice."""
    from scantool_public.features import write_job

    folder = bench.job()
    seen = []

    class Full:
        n = 0

        def write(self, _t):
            Full.n += 1
            if Full.n > 1:
                raise OSError(28, "No space left on device")

        def flush(self):
            pass

        close = flush

    def fake_run(**kw):
        for _ in range(3):
            kw["log"]("x")
            kw["activity"]("y", pct=1)
            kw["progress"]({"text": "z"})
        seen.append(1)
        return {"ok": True, "error": "", "dests_done": 2, "path": ""}

    monkeypatch.setattr(wp._Report, "_open", staticmethod(lambda _p: Full()))
    monkeypatch.setattr(write_job, "run_write_job", fake_run)
    assert wp.worker_main(folder) == 0 and seen == [1]


def test_a_job_that_could_not_even_say_hello_is_not_begun(bench, monkeypatch):
    from scantool_public.features import write_job

    began = []
    monkeypatch.setattr(wp._Report, "_open", staticmethod(lambda _p: None))
    monkeypatch.setattr(write_job, "run_write_job", lambda **k: began.append(1))
    assert wp.worker_main(bench.job()) == 2 and not began


def test_unproven_boot_blocks_are_known_to_the_window(bench):
    """The guard that keeps every other job away from such a module reads this list, in the window's process."""
    folder = bench.job()
    (folder / "events.jsonl").write_text(
        json.dumps({"kind": "log", "text": "x", "boot": {"0": "boot 0x00000"}}) + "\n"
        + json.dumps({"kind": "done", "boot": {"0": "boot 0x00000"}, "payload": {"ok": False, "error": "e"}}) + "\n")
    wp.follow(folder, lambda _e: None, never)
    assert e92_write._BOOT_UNPROVEN == {0: "boot 0x00000"} and "BOOT IS NOT COMPLETE" in e92_write.boot_unsafe_note()


def test_leftovers_are_removed_and_running_jobs_are_not(bench):
    old = bench.job()
    (old / "events.jsonl").write_text("{}\n")
    (old / "job.json").unlink()
    fresh = bench.job()
    wp.sweep()
    assert not old.exists() and wp.unfinished_jobs() == [fresh]
    wp.discard(fresh)
    assert not fresh.exists()


# ------------------------------------------------------------- started by a tool that ends what it started
def test_a_write_process_that_would_be_ended_does_not_begin(bench, monkeypatch):
    from scantool_public.features import write_job

    began, folder = [], bench.job()
    monkeypatch.setattr(launch_guard, "_job_limits", lambda: 0x2000)
    monkeypatch.setattr(write_job, "run_write_job", lambda **k: began.append(1))
    assert wp.worker_main(folder) == 1 and not began
    got = wp.follow(folder, lambda _e: None, never)
    assert "double-click in Explorer" in got["error"] and "Nothing was written." in got["error"]
    assert not got.get("no_reconnect") and "Do NOT power off" not in got["error"]


@pytest.mark.parametrize("cmd", ["e92_read", "e92_shadow", "write"])
def test_reads_and_writes_are_refused_when_this_program_would_be_ended(session, monkeypatch, cmd):
    touched, errors = [], []
    for name in ("_do_e92", "_do_e92_shadow", "_do_write"):
        monkeypatch.setattr(session, name, lambda *a, _n=name, **k: touched.append(_n))
    session.error.connect(errors.append)
    args = {"e92_read": (False,), "write": (Path("x"), (0x40000,), False, False, False)}.get(cmd, ())
    monkeypatch.setattr(launch_guard, "_job_limits", lambda: 0x2000)
    session._q.put((cmd, *args))
    assert wait(lambda: errors) and errors == [launch_guard.TEXT] and not touched
    monkeypatch.setattr(launch_guard, "_job_limits", lambda: 0x1000)       # a job object that ends nobody
    session._q.put((cmd, *args))
    assert wait(lambda: touched) and len(errors) == 1


def test_the_job_object_question_on_this_system():
    import ctypes

    assert ctypes.sizeof(launch_guard._Extended) == 144                   # what Windows checks, 64 bit
    assert isinstance(REAL_JOB_LIMITS(), int)


@pytest.mark.skipif(os.name != "nt", reason="job objects are a Windows thing")
def test_a_program_in_such_a_job_object_knows_it_and_is_ended_with_exit_code_0():
    """The real thing: a job object that ends its members, a program in it, and the job object closed."""
    import ctypes

    g = launch_guard
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateJobObjectW.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    k.CreateJobObjectW.restype = ctypes.c_void_p
    k.SetInformationJobObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_uint32]
    k.AssignProcessToJobObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    k.CloseHandle.argtypes = [ctypes.c_void_p]
    job, info = k.CreateJobObjectW(None, None), g._Extended()
    info.Basic.LimitFlags = g.KILL_ON_CLOSE
    assert k.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info))
    code = ("import sys, time; sys.stdin.readline(); from scantool_public import launch_guard as g; "
            "print(g.ends_with_its_starter(), flush=True); time.sleep(60)")
    child = subprocess.Popen([sys.executable, "-c", code], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
                             cwd=str(HERE.parent))
    try:
        assert k.AssignProcessToJobObject(job, int(child._handle))
        child.stdin.write("go\n")
        child.stdin.flush()
        assert child.stdout.readline().strip() == "True"
        k.CloseHandle(job)
        assert child.wait(10) == 0
    finally:
        if child.poll() is None:
            child.kill()


@pytest.fixture
def session(tmp_path, monkeypatch):
    from PySide6.QtWidgets import QApplication

    import scantool_public.session as sess

    app = QApplication.instance() or QApplication(sys.argv[:1])
    monkeypatch.setattr(sess, "LOGS_DIR", tmp_path / "logs")
    monkeypatch.setattr(sess, "ensure_user_dirs", lambda: (tmp_path / "logs").mkdir(exist_ok=True))
    s = sess.Session()
    s._reconnect_after_read = False
    yield s
    app.processEvents()
    s._current_op = ""
    s.shutdown()
