"""One runtime lock for Gate and Verify, shared by local checkouts of this user."""
import fcntl
import os
import stat
import sys
import time
from contextlib import contextmanager
from pathlib import Path

from .util import FactoryError

LOCK_WAIT = 7200


def lock_path():
    uid = os.geteuid()
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    linux_runtime = Path(f"/run/user/{uid}")
    try:
        if runtime:
            directory = Path(runtime)
        elif sys.platform == "linux" and linux_runtime.is_dir():
            directory = linux_runtime
        else:
            directory = Path(f"/tmp/factory-{uid}")
            directory.mkdir(mode=0o700, exist_ok=True)
        info = directory.lstat()
    except OSError as error:
        raise FactoryError(f"Cannot access Factory runtime directory: {error}") from error
    if not directory.is_absolute() or not stat.S_ISDIR(info.st_mode) or info.st_uid != uid or info.st_mode & 0o077:
        raise FactoryError(f"Factory needs an absolute, private runtime directory owned by this user: {directory}")
    return directory / "factory-gate.lock"


def reject_outer_lock(path):
    """Detect the same flock even when a wrapper keeps its descriptor in a parent."""
    if sys.platform != "linux":
        return
    try:
        info = path.stat()
    except OSError:
        return
    file_id = f"{os.major(info.st_dev):02x}:{os.minor(info.st_dev):02x}:{info.st_ino}"
    pid = os.getpid()
    while pid > 1:
        proc = Path(f"/proc/{pid}")
        try:
            for fd in (proc / "fdinfo").iterdir():
                try:
                    lines = fd.read_text().splitlines()
                except OSError:
                    continue
                for line in lines:
                    fields = line.split()
                    if len(fields) == 9 and fields[0] == "lock:" and fields[2] == "FLOCK" and fields[6] == file_id:
                        raise FactoryError(f"A caller holds {path}. Run Factory directly, outside the outer flock or heavy wrapper.")
            status = (proc / "status").read_text().splitlines()
        except OSError:
            return
        pid = next((int(line.split()[1]) for line in status if line.startswith("PPid:")), 0)


@contextmanager
def acquire():
    try:
        path = lock_path()
        reject_outer_lock(path)
        fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    except OSError as error:
        raise FactoryError(f"Cannot open Factory work lock: {error}") from error
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid():
            raise FactoryError(f"Factory work lock must be a regular file owned by this user: {path}")
        deadline = time.monotonic() + LOCK_WAIT
        waiting = False
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if not waiting:
                    print(f"Waiting for Factory work lock {path}. Run Factory directly if a wrapper holds this lock.",
                          file=sys.stderr, flush=True)
                    waiting = True
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise FactoryError(f"Timed out waiting for Factory work lock {path} after {LOCK_WAIT} seconds.")
                time.sleep(min(1, remaining))
            except OSError as error:
                raise FactoryError(f"Cannot acquire Factory work lock {path}: {error}") from error
        yield fd
    finally:
        # A command that survives its runner keeps the same flock until it exits.
        os.close(fd)
