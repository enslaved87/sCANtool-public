"""The real entry of the write process, with a made-up module instead of an adapter.

argv: --write-job <job folder> <state folder>. In the state folder:
  nor.bin     the module's flash, kept by the operating system when this process is killed
  frames.bin  every frame sent, 8 bytes each
  facts.json  what the test wants to know
"""

import json
import mmap
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parent), str(HERE)]


def main() -> int:
    import test_write_e2e_fake_bus as fake
    from scantool_public import launch_guard
    from scantool_public.features import e92_write, write_job
    from scantool_public.paths import add_vendor_to_path

    state = Path(sys.argv[3])
    pace = float((state / "pace").read_text()) if (state / "pace").exists() else 0.0
    add_vendor_to_path()
    import ecu_bin_extractor

    ecu_bin_extractor.E92BinExtractor = fake.FakeExtractor
    real_sleep = time.sleep
    e92_write.time = type("T", (), {"sleep": staticmethod(lambda _s: None), "time": time.time,
                                    "monotonic": time.monotonic, "strftime": time.strftime})
    e92_write._erase_timeout = lambda _d: 0.5
    fh = open(state / "nor.bin", "r+b")
    world = fake.World(b"")
    world.nor = mmap.mmap(fh.fileno(), 0)
    frames = open(state / "frames.bin", "ab", buffering=0)

    class Bus(fake.FakeBus):
        def send(self, msg):
            frames.write(bytes(msg.data)[:8].ljust(8, b"\x00"))
            super().send(msg)

        def _program(self, addr, chunk):
            super()._program(addr, chunk)
            real_sleep(pace)

    bus = Bus(world)

    def open_bus(spec, bitrate):
        if spec.get("channel") == "busy":
            raise OSError("adapter is in use")
        return bus

    write_job.open_raw_bus = open_bus
    launch_guard._job_limits = lambda: 0        # see conftest.py
    from scantool_public import app

    code = app.run([sys.argv[0], sys.argv[1], sys.argv[2]])
    (state / "facts.json").write_text(json.dumps({
        "qt": any(m.startswith("PySide6") for m in sys.modules), "resets": bus.resets, "erases": bus.erases, "code": code}))
    return code


if __name__ == "__main__":
    sys.exit(main())
