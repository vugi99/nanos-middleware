"""Per-run memory containment; virtual address space is never treated as RSS."""

import os
import subprocess
import sys
import warnings
from pathlib import Path

DEFAULT_MAX_MEMORY_MB = 1024


def validate_limit(value):
    if type(value) is not int or value < 0:
        raise ValueError(
            "max_memory_mb must be a non-negative integer (0 is unlimited)"
        )
    return value


def verify_cgroup_migration(group):
    """Probe actual migration permissions without moving the runtime controller."""
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import os,sys; from pathlib import Path; "
            "Path(sys.argv[1], 'cgroup.procs').write_text(str(os.getpid()))",
            str(group),
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
        timeout=5,
    )
    if result.returncode:
        raise OSError(
            "Delegated process migration failed: " + result.stderr.strip()[-1024:]
        )


def prepare_cgroup(run_id, limit_mb, root=None, *, required=False):
    """Use only a new child of an operator-delegated v2 subtree."""
    explicit_root = root is not None

    def unavailable(reason):
        message = "CGROUP_UNAVAILABLE: " + reason
        if required:
            raise RuntimeError(message)
        if explicit_root:
            warnings.warn(message + "; using sampled RSS watchdog", RuntimeWarning)
        return None

    if not limit_mb:
        if required:
            return unavailable("a positive memory limit is required")
        return None
    if sys.platform != "linux":
        return unavailable("Linux cgroup v2 is required")
    if root is None:
        try:
            entries = Path("/proc/self/cgroup").read_text().splitlines()
        except OSError as exc:
            return unavailable(str(exc))
        relative = next((line[3:] for line in entries if line.startswith("0::")), "")
        if ".." in Path(relative).parts:
            return unavailable("cannot resolve the current cgroup")
        root = Path("/sys/fs/cgroup") / relative.lstrip("/")
    if not (Path(root) / "cgroup.controllers").is_file():
        return unavailable(f"{root} is not an accessible delegated cgroup v2 root")
    group = Path(root) / ("nanos-" + run_id)
    created = False
    try:
        group.mkdir(mode=0o700)
        created = True
        if not (group / "memory.max").is_file():
            raise OSError("Delegated memory controller is unavailable")
        (group / "memory.max").write_text(str(limit_mb * 1024 * 1024))
        (group / "memory.swap.max").write_text("0")
        (group / "memory.oom.group").write_text("1")
        if not os.access(group / "cgroup.procs", os.W_OK):
            raise OSError("Delegated process migration is unavailable")
        verify_cgroup_migration(group)
        return group
    except (OSError, subprocess.TimeoutExpired) as exc:
        try:
            if created:
                group.rmdir()
        except OSError:
            pass
        return unavailable(f"cannot configure memory containment under {root}: {exc}")


def linux_group_rss(group_id, exclude_pid):
    """Sample resident pages of the private host-anchored process group."""
    total = 0
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit() or int(entry.name) == exclude_pid:
            continue
        try:
            fields = (entry / "stat").read_text().rsplit(")", 1)[1].split()
            if int(fields[2]) == group_id:
                total += int(fields[21]) * os.sysconf("SC_PAGE_SIZE")
        except (FileNotFoundError, ProcessLookupError):
            continue
        except PermissionError:
            # /proc hidepid entries outside this private group are inaccessible.
            continue
    return total


def cgroup_oom(group):
    if group is None:
        return False
    values = dict(
        line.split() for line in (group / "memory.events").read_text().splitlines()
    )
    return int(values.get("oom_kill", 0)) > 0


def memory_snapshot(limit_mb, rss_bytes, backend, run_id, cgroup=None):
    return dict(
        limit_mb=limit_mb,
        rss_bytes=rss_bytes,
        backend=backend,
        run_id=run_id,
        unlimited=limit_mb == 0,
        cgroup_bytes=int((cgroup / "memory.current").read_text()) if cgroup else None,
        cgroup_peak_bytes=int((cgroup / "memory.peak").read_text())
        if cgroup and (cgroup / "memory.peak").exists()
        else None,
    )
