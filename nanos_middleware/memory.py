"""Per-run memory containment; virtual address space is never treated as RSS."""

import os
import sys
from pathlib import Path

DEFAULT_MAX_MEMORY_MB = 1024


def validate_limit(value):
    if type(value) is not int or value < 0:
        raise ValueError(
            "max_memory_mb must be a non-negative integer (0 is unlimited)"
        )
    return value


def prepare_cgroup(run_id, limit_mb, root=None):
    """Use only a new child of an operator-delegated v2 subtree."""
    if not limit_mb or sys.platform != "linux":
        return None
    if root is None:
        entries = Path("/proc/self/cgroup").read_text().splitlines()
        relative = next((line[3:] for line in entries if line.startswith("0::")), "")
        if ".." in Path(relative).parts:
            return None
        root = Path("/sys/fs/cgroup") / relative.lstrip("/")
    if not (Path(root) / "cgroup.controllers").is_file():
        return None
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
        return group
    except OSError:
        try:
            if created:
                group.rmdir()
        except OSError:
            pass
        return None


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
    )
