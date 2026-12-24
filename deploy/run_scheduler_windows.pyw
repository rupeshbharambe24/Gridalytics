"""Windowless launcher for the data scheduler (started by Windows Task Scheduler).

Runs ``python -m src.data.scheduler`` from the repo's .venv with a hidden console
(so helper programs such as tesseract don't flash windows) and appends its output
to %LOCALAPPDATA%/Gridalytics/scheduler.log. Exits when the scheduler exits; the
task's repeating trigger starts it again. Install: deploy/install_scheduler_task.ps1
"""
import ctypes
import os
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
LOG_DIR = Path(os.environ["LOCALAPPDATA"]) / "Gridalytics"
MAX_LOG_BYTES = 10 * 1024 * 1024

def kill_child_with_parent(child: subprocess.Popen):
    """Tie the child to this process with a kill-on-close job object.

    Without it, stopping the task kills only this launcher; the scheduler would
    live on and the next start would create a second collector. Keep the returned
    handle referenced: Windows closes it (and kills the child) when we exit.
    """
    class Limits(ctypes.Structure):  # JOBOBJECT_EXTENDED_LIMIT_INFORMATION
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", ctypes.c_uint32), ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", ctypes.c_uint32),
            ("Affinity", ctypes.c_size_t), ("PriorityClass", ctypes.c_uint32),
            ("SchedulingClass", ctypes.c_uint32), ("IoInfo", ctypes.c_uint64 * 6),
            ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateJobObjectW.restype = ctypes.c_void_p
    job = ctypes.c_void_p(k32.CreateJobObjectW(None, None))
    limits = Limits(LimitFlags=0x2000)  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if not (job and k32.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits))
            and k32.AssignProcessToJobObject(job, ctypes.c_void_p(int(child._handle)))):
        child.kill()
        raise ctypes.WinError(ctypes.get_last_error())
    return job


LOG_DIR.mkdir(parents=True, exist_ok=True)
log_path = LOG_DIR / "scheduler.log"
if log_path.exists() and log_path.stat().st_size > MAX_LOG_BYTES:
    log_path.replace(LOG_DIR / "scheduler.old.log")

env = {**os.environ, "PYTHONUNBUFFERED": "1", "PYTHONIOENCODING": "utf-8"}
with open(log_path, "a", encoding="utf-8") as log:
    child = subprocess.Popen(
        [str(REPO / ".venv" / "Scripts" / "python.exe"), "-m", "src.data.scheduler"],
        cwd=REPO, env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    job = kill_child_with_parent(child)
    sys.exit(child.wait())
