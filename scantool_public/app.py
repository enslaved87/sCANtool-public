"""Application entry."""

from __future__ import annotations

import os
import sys
import time
import traceback
from pathlib import Path


def apply_chrome(app) -> None:
    from scantool_public.theme import apply

    apply(app)


_FAULT_FILE = None


def _arm_fault_log() -> None:
    """Dump every thread every 20 s, and on a hard crash.

    The full read's process has been dying with no Python traceback and no
    Windows error record. The repeating dump is the last stack we can keep.
    """
    global _FAULT_FILE
    import faulthandler

    tmp = os.environ.get("TEMP") or os.environ.get("TMP") or "."
    path = Path(tmp) / "scantool-fault.txt"
    _FAULT_FILE = open(path, "wb", buffering=0)
    faulthandler.enable(_FAULT_FILE, all_threads=True)
    faulthandler.dump_traceback_later(20, repeat=True, file=_FAULT_FILE)


def _crash_log(text: str) -> Path | None:
    tmp = os.environ.get("TEMP") or os.environ.get("TMP") or "."
    candidates = [Path(tmp) / "scantool-public-crash.txt"]
    try:
        from scantool_public.paths import LOGS_DIR

        candidates.insert(0, LOGS_DIR / "startup_crash.txt")
    except Exception:
        pass
    for path in candidates:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
            return path
        except Exception:
            continue
    return None


def _alert(title: str, body: str) -> None:
    try:
        from PySide6.QtWidgets import QApplication, QMessageBox

        app = QApplication.instance()
        if app is None:
            app = QApplication(sys.argv[:1])
        QMessageBox.critical(None, title, body)
        return
    except Exception:
        pass
    try:
        import ctypes

        ctypes.windll.user32.MessageBoxW(0, body, title, 0x10)
    except Exception:
        pass


def _note_loop_ended(win, reason: str, stays: int) -> None:
    """The GUI loop returned while a read or a write was still running.

    That is how a full read lost its process and left the kernel in the ECM.
    The loop is entered again. This line is the evidence if it happens.
    """
    try:
        from scantool_public.paths import LOGS_DIR, ensure_user_dirs

        ensure_user_dirs()
        visible = False
        try:
            visible = bool(win.isVisible())
        except Exception:
            visible = False
        line = (
            time.strftime("%Y-%m-%d %H:%M:%S")
            + f" gui loop ended during a job ({stays}): {reason}"
            + f" visible={visible}\n"
        )
        with (LOGS_DIR / "stay_open.txt").open("a", encoding="utf-8") as fh:
            fh.write(line)
    except Exception:
        pass


def _job_still_running(win) -> str:
    """Why the GUI must keep running, or ''.

    The close-blocker text can be empty for a moment even though the worker
    is inside a read or a write. Ending the process then is what left the
    kernel in the ECM. The thread and its job name are the check.
    """
    try:
        reason = str(win._close_blocker() or "")
    except Exception:
        reason = ""
    if reason:
        return reason
    session = getattr(win, "_session", None)
    if session is None:
        return ""
    try:
        op = str(getattr(session, "current_op", "") or "")
        alive = bool(session._thread.is_alive())
    except Exception:
        return ""
    if alive and op in ("write", "e92_read", "e92_shadow"):
        return op
    return ""


def run_event_loop(app, win) -> int:
    """Run the GUI. If it ends during a read or a write, run it again.

    The worker thread is not a daemon, but returning from here still destroys
    Qt while that thread is inside the ECU job. Re-enter instead. After a
    few immediate returns, shut the job down and wait until the module is
    back on its own software before Qt is destroyed.
    """
    code = 0
    stays = 0
    while True:
        code = app.exec()
        reason = _job_still_running(win)
        if not reason:
            break
        stays += 1
        _note_loop_ended(win, reason, stays)
        if stays >= 5:
            break
    try:
        win._session.shutdown()
    except Exception:
        pass
    return code


def run(argv: list[str] | None = None) -> int:
    os.environ.setdefault("QT_ENABLE_HIGHDPI_SCALING", "1")
    # Qt's UI Automation provider raises 0x8001010D on the GUI thread when a
    # client is attached. That exception ends the process. The read kernel
    # is then left in the ECM. The provider stays off.
    os.environ["QT_ACCESSIBILITY"] = "0"
    # Left on, this dump handler turns a recoverable UI Automation fault
    # (0x8001010D) into a dead process. Arm it only when asked.
    if os.environ.get("SCANTOOL_FAULT_LOG") == "1":
        try:
            _arm_fault_log()
        except Exception:
            pass
    argv = list(argv) if argv is not None else sys.argv

    def _hook(typ, val, tb) -> None:
        text = "".join(traceback.format_exception(typ, val, tb))
        path = _crash_log(text)
        extra = f"\n\nLog: {path}" if path else ""
        _alert("sCANtool Public error", f"{typ.__name__}: {val}{extra}")

    sys.excepthook = _hook
    try:
        from PySide6.QtWidgets import QApplication, QMessageBox

        from scantool_public import PRODUCT_NAME
        from scantool_public.main_window import MainWindow
        from scantool_public.paths import ensure_user_dirs

        app = QApplication(argv)
        app.setApplicationName(PRODUCT_NAME)
        try:
            ensure_user_dirs()
        except OSError as exc:
            QMessageBox.warning(
                None,
                PRODUCT_NAME,
                "Could not create Documents\\sCANtool Public folders "
                f"({exc}). Prefs and dumps may not save.",
            )
        apply_chrome(app)
        # The last window closing must not end the process during a read or
        # a write. closeEvent calls quit() itself, and only when the job is over.
        app.setQuitOnLastWindowClosed(False)
        app.setProperty("sc_quit_on_close", True)
        win = MainWindow()
        app.installEventFilter(win)
        win.show()

        def _about_to_quit() -> None:
            # Who asked the loop to end. A normal close has an empty blocker.
            # A close during a read should have been refused before this runs.
            reason = ""
            try:
                reason = str(win._close_blocker() or "")
            except Exception:
                reason = ""
            stack = "".join(traceback.format_stack(limit=20))
            try:
                from scantool_public.paths import LOGS_DIR, ensure_user_dirs

                ensure_user_dirs()
                with (LOGS_DIR / "stay_open.txt").open("a", encoding="utf-8") as fh:
                    fh.write(
                        time.strftime("%Y-%m-%d %H:%M:%S")
                        + f" aboutToQuit blocker={reason!r}\n{stack}\n"
                    )
            except Exception:
                pass

        app.aboutToQuit.connect(_about_to_quit)
        return run_event_loop(app, win)
    except Exception as exc:
        text = traceback.format_exc()
        path = _crash_log(text)
        extra = f"\n\nLog: {path}" if path else ""
        _alert(
            "sCANtool Public failed to start",
            f"{type(exc).__name__}: {exc}{extra}",
        )
        return 1
