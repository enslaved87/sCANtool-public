"""Was this program started in a way that ends it without a warning? Windows only.

2027-01-01: for three days sCANtool vanished in the middle of reads and
writes, with exit code 0 and no crash record. It had been started from a
command tool. Windows lets such a tool put everything it starts into a job
object that ends its members when the tool closes it. A harmless test program
started the same way was ended after five minutes. The same program started
from Explorer was not.
"""

from __future__ import annotations

import ctypes
import os
from ctypes import c_int64, c_size_t, c_uint32, c_uint64, c_void_p

KILL_ON_CLOSE = 0x2000
_EXTENDED_LIMITS = 9

TEXT = (
    "sCANtool was started by another program that will end it without a warning, for example "
    "a command window tool or a script runner. That could stop the job in the middle and leave "
    "the module half done. Close sCANtool and start it with a double-click in Explorer. "
    "Nothing was sent to the module."
)


class _Basic(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", c_int64),
        ("PerJobUserTimeLimit", c_int64),
        ("LimitFlags", c_uint32),
        ("MinimumWorkingSetSize", c_size_t),
        ("MaximumWorkingSetSize", c_size_t),
        ("ActiveProcessLimit", c_uint32),
        ("Affinity", c_size_t),
        ("PriorityClass", c_uint32),
        ("SchedulingClass", c_uint32),
    ]


class _Extended(ctypes.Structure):
    _fields_ = [
        ("Basic", _Basic),
        ("Io", c_uint64 * 6),
        ("ProcessMemoryLimit", c_size_t),
        ("JobMemoryLimit", c_size_t),
        ("PeakProcessMemoryUsed", c_size_t),
        ("PeakJobMemoryUsed", c_size_t),
    ]


def _job_limits() -> int:
    """Limit flags of the job object this process is in, 0 when it is in none.

    Windows shows the innermost job object only.
    """
    if os.name != "nt":
        return 0
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.GetCurrentProcess.restype = c_void_p
    k.IsProcessInJob.argtypes = [c_void_p, c_void_p, ctypes.POINTER(c_uint32)]
    k.QueryInformationJobObject.argtypes = [c_void_p, c_uint32, c_void_p, c_uint32, c_void_p]
    inside, info = c_uint32(0), _Extended()
    if not k.IsProcessInJob(k.GetCurrentProcess(), None, ctypes.byref(inside)) or not inside.value:
        return 0
    if not k.QueryInformationJobObject(
        None, _EXTENDED_LIMITS, ctypes.byref(info), ctypes.sizeof(info), None
    ):
        return 0
    return int(info.Basic.LimitFlags)


def ends_with_its_starter() -> bool:
    try:
        return bool(_job_limits() & KILL_ON_CLOSE)
    except Exception:
        return False
