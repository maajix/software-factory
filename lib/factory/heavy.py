"""Optional systemd user-slice execution for Factory's long-running commands."""
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from . import work_lock
from .util import FACTORY_BIN, FactoryError

SLICE = "heavy.slice"
MEMORY_MAX = 10 * 1024**3
ENVIRONMENT = "factory-environment"
VERIFY_SCOPE = "_FACTORY_VERIFY_SCOPE"


def systemd(*command):
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise FactoryError(f"{command[0]}: {error}") from error
    if result.returncode:
        raise FactoryError(result.stderr.strip() or f"{command[0]} exited {result.returncode}")
    return result.stdout


def unit_properties(unit, *properties):
    output = systemd("systemctl", "--user", "show", *(f"--property={p}" for p in properties), "--", unit)
    fields = dict(line.split("=", 1) for line in output.splitlines() if "=" in line)
    if not all(name in fields for name in properties):
        raise FactoryError(f"systemctl did not return the requested properties for {unit}")
    return fields


def installed_slice():
    config = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    if (config / "systemd/user" / SLICE).exists():
        return True
    try:
        paths = systemd("systemd-analyze", "--user", "unit-paths").splitlines()
    except FactoryError:
        return False
    return any((Path(path) / SLICE).exists() for path in paths)


def capped(value):
    return value.isdecimal() and 0 < int(value) <= MEMORY_MAX


def slice_group(*, required=False):
    """Return the slice's cgroup (empty if inactive), or None on a portable host."""
    required = required or os.environ.get("FACTORY_HEAVY") == "1"
    if sys.platform != "linux" and not required:
        return None
    try:
        info = unit_properties(SLICE, "LoadState", "MemoryMax", "ControlGroup")
    except FactoryError as error:
        if required or installed_slice():
            raise FactoryError(f"Cannot check the configured {SLICE}: {error}") from error
        return None
    if info["LoadState"] == "not-found" and not (required or installed_slice()):
        return None
    if info["LoadState"] != "loaded" or not capped(info["MemoryMax"]):
        raise FactoryError(f"{SLICE} must be loaded with MemoryMax of at most 10 GiB.")
    return info["ControlGroup"]


def inside_slice(group):
    if not group:
        return False
    try:
        membership = Path("/proc/self/cgroup").read_text().splitlines()
        return any(line.startswith(f"0::{group}/") for line in membership) and capped(
            (Path("/sys/fs/cgroup") / group.lstrip("/") / "memory.max").read_text().strip())
    except OSError:
        return False


def enter_verify(argv):
    work_lock.reject_outer_lock(work_lock.lock_path())
    entering = os.environ.pop(VERIFY_SCOPE, None)
    group = slice_group(required=bool(entering))
    if group is None or inside_slice(group):
        return
    if entering:
        raise FactoryError(f"Verify did not enter the memory-limited {SLICE}.")
    try:
        os.execvpe("systemd-run", ["systemd-run", "--user", "--scope", "--quiet", "--collect",
                                  "--expand-environment=no", f"--slice={SLICE}", "--",
                                  sys.executable, str(FACTORY_BIN), *argv],
                   {**os.environ, VERIFY_SCOPE: "1"})
    except OSError as error:
        raise FactoryError(f"Cannot start verify in {SLICE}: {error}") from error


def start_gate_service(unit, root, rid, token, log):
    # A credential keeps exported secrets out of unit properties, arguments and on-disk run state.
    with tempfile.TemporaryFile() as env:
        env.write(json.dumps(dict(os.environ)).encode())
        env.flush()
        systemd("systemd-run", "--user", "--quiet", "--collect", "--service-type=exec",
                "--expand-environment=no", f"--slice={SLICE}", f"--unit={unit}",
                "--property=OOMPolicy=kill", f"--working-directory={root}",
                f"--property=StandardOutput=append:{log}", "--property=StandardError=inherit",
                f"--property=LoadCredential={ENVIRONMENT}:/proc/{os.getpid()}/fd/{env.fileno()}",
                "--", sys.executable, "-B", str(FACTORY_BIN), "--root", str(root),
                "gate-run", rid, token, "--service-environment")


def exec_gate_with_environment(root, rid, token):
    credentials = os.environ.get("CREDENTIALS_DIRECTORY")
    if not credentials or not inside_slice(slice_group(required=True)):
        raise FactoryError(f"The gate service did not enter the memory-limited {SLICE}.")
    try:
        env = json.loads((Path(credentials) / ENVIRONMENT).read_bytes())
    except (OSError, ValueError) as error:
        raise FactoryError(f"Cannot restore the gate service environment: {error}") from error
    try:
        os.execve(sys.executable, [sys.executable, str(FACTORY_BIN), "--root", root, "gate-run", rid, token], env)
    except OSError as error:
        raise FactoryError(f"Cannot execute the gate runner: {error}") from error
