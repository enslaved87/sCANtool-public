"""A window's session (real code) that starts a write and then lives on until it is killed. argv: image, state folder."""

import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parent), str(HERE)]


def main() -> None:
    from PySide6.QtCore import QCoreApplication

    from scantool_public import launch_guard, session, write_process

    app = QCoreApplication([])
    launch_guard._job_limits = lambda: 0        # see conftest.py
    state = sys.argv[2]
    write_process.worker_command = lambda folder: [
        sys.executable, str(HERE / "_write_worker_fake.py"), write_process.SWITCH, str(folder), state]
    s = session.Session()
    s._last_spec = {"kind": "kvaser", "interface": "kvaser", "channel": 0, "raw_can": True}
    s.error.connect(lambda text: (print(text, flush=True), sys.exit(1)))
    s.write_progress.connect(lambda info: print(info["text"], flush=True))
    s.start_write(Path(sys.argv[1]), (0x40000, 0x60000))
    s._reconnect_after_read = False
    while True:
        app.processEvents()
        time.sleep(0.01)


if __name__ == "__main__":
    main()
