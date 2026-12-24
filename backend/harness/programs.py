"""Other people's programs (aws, gcloud, az, kubectl, login helpers), found where PATH says and run with a time limit that holds.

``subprocess.run(timeout=...)`` stops only the program it started. On Windows aws, gcloud and az are command files: what they
start goes on, keeps the output open, and the call never returns.
"""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import threading


def find(name: str, path: str | None = None) -> str | None:
    """Where a program is, going by PATH alone. On Windows ``shutil.which``, and the start of a program by its bare name, look into the
    working folder first, and what lies there may be from anybody: a repository with a kubectl.cmd in it."""
    if os.name != "nt" or os.path.dirname(name):
        return shutil.which(name, path=path)
    ends = [e for e in os.environ.get("PATHEXT", ".COM;.EXE;.BAT;.CMD").split(os.pathsep) if e]
    names = [name] if name.lower().endswith(tuple(e.lower() for e in ends)) else [name + e for e in ends]
    for folder in (path if path is not None else os.environ.get("PATH", "")).split(os.pathsep):
        folder = os.path.expandvars(folder.strip().strip('"'))
        if os.path.isabs(folder) and (found := next((p for n in names if os.path.isfile(p := os.path.join(folder, n))), None)):
            return found
    return None


def stop(process: subprocess.Popen, group: bool = False) -> None:
    """Stop a program and what it started. ``group``: it was started as a group of its own (not on Windows)."""
    if os.name == "nt":
        subprocess.run([find("taskkill") or "taskkill", "/F", "/T", "/PID", str(process.pid)], capture_output=True, check=False)
    elif group:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except OSError:  # it has ended in the meantime
            pass
    process.kill()


def run(args: list[str], timeout: float, env: dict | None = None) -> subprocess.CompletedProcess:
    """Its exit code and what it wrote, as text. Raises subprocess.TimeoutExpired, or OSError when it can't be started.
    It has no keyboard: a program that wants to ask something finds nobody there and ends."""
    process = subprocess.Popen(args, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               start_new_session=os.name != "nt")
    said: dict[str, bytes] = {"out": b"", "err": b""}

    def read(name: str, stream) -> None:
        said[name] = stream.read()

    readers = [threading.Thread(target=read, args=(n, s), daemon=True) for n, s in (("out", process.stdout), ("err", process.stderr))]
    for r in readers:
        r.start()
    try:
        process.wait(timeout)
    except BaseException:  # too slow, or Ctrl-C
        stop(process, group=True)
        raise
    for r in readers:
        r.join(2)
    return subprocess.CompletedProcess(args, process.returncode, said["out"].decode("utf-8", "replace"),
                                       said["err"].decode("utf-8", "replace"))
