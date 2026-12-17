"""Read engine build literals next to engine-specific strings, never UE product versions."""

import mmap
import os
import re
import time
from pathlib import Path


def installation(path, kind):
    path = Path(path).absolute()
    result = {
        "path": str(path),
        "status": "unknown",
        "version": None,
        "source": "engine_build_literal",
        "checked_at": time.time(),
        "identity": None,
    }
    try:
        with path.open("rb") as file:
            stat = os.fstat(file.fileno())
            result["identity"] = {
                "inode": stat.st_ino,
                "size": stat.st_size,
                "mtime_ns": stat.st_mtime_ns,
                "ctime_ns": stat.st_ctime_ns,
            }
            if stat.st_size == 0:
                return result
            with mmap.mmap(file.fileno(), 0, access=mmap.ACCESS_READ) as data:
                if kind == "server":
                    anchors = (
                        b"Failed to erase Entity #",
                        b"Re-Spawning Entity ID #",
                    )
                    matches = set(
                        re.findall(
                            rb"\x00([0-9]+\.[0-9]+\.[0-9]+)\x00+(?:"
                            + b"|".join(re.escape(anchor) for anchor in anchors)
                            + b")",
                            data,
                        )
                    )
                    if not matches:
                        # Windows PE builds (1.176+) place the engine version in .rdata
                        # next to Destroying Framework. with NUL padding/string pooling.
                        matches = set(
                            re.findall(
                                rb"\x00([0-9]+\.[0-9]+\.[0-9]+)\x00+"
                                rb"(?:[^0-9\x00]\x00+Player\x00+)?"
                                rb"Destroying Framework\.",
                                data,
                            )
                        )
                else:
                    # MSVC/clang-cl string pooling can omit a leading NUL before the literal.
                    matches = set(
                        re.findall(
                            rb"(?<![0-9.])([0-9]+\.[0-9]+\.[0-9]+)\x00+"
                            rb"Destroying Framework\.",
                            data,
                        )
                    )
            if len(matches) == 1:
                result.update(status="known", version=matches.pop().decode("ascii"))
            else:
                result["detail"] = "Unrecognized or ambiguous engine build metadata"
    except (OSError, ValueError) as error:
        result["detail"] = str(error)
    return result


def client_installation(executable):
    executable = Path(executable)
    shipping = (
        executable.parent / "NanosWorld/Binaries/Win64/NanosWorld-Win64-Shipping.exe"
    )
    result = installation(shipping if shipping.is_file() else executable, "client")
    result["launcher"] = installation(executable, "client")
    return result


def compare(server, client, policy="reject_unknown"):
    if policy not in ("reject_unknown", "allow_unknown"):
        raise ValueError("Version policy must be reject_unknown or allow_unknown")
    known = server["status"] == client["status"] == "known"
    status = (
        ("compatible" if server["version"] == client["version"] else "mismatch")
        if known
        else "unknown"
    )
    result = {
        "server": server,
        "client": client,
        "status": status,
        "policy": policy,
        "comparison": "conservative_exact_engine_build",
        "allowed": status == "compatible"
        or (status == "unknown" and policy == "allow_unknown"),
    }

    if status == "unknown":
        result["detail"] = (
            "Engine build metadata is unknown or ambiguous; policy version_policy="
            + policy
            + (
                " rejects launch. After checking the installations, the operator may set version_policy=allow_unknown; known mismatches remain rejected."
                if policy == "reject_unknown"
                else " permits unknown metadata; compatibility is unverified."
            )
        )
    elif status == "mismatch":
        result["detail"] = (
            "Known server/client engine versions differ; update the installations to matching builds."
        )
    return result
