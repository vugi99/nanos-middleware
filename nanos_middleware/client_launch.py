"""Launch-scoped client log attribution and terminal launch-failure classification.

A Windows light client can start, stay alive and never connect. The reason exists
only in that client's Unreal log, which is shared between concurrently running
clients and rotated between sessions, so a bounded "newest client log" tail
cannot be attributed to one launch and stale FATAL lines from a peer or a
previous client must never be reported as the current launch's failure.

Every managed launch is tagged with ``-nanos-session-<run_id>`` on its command
line and Unreal writes the command line into the log file it uses. Attribution
therefore requires the run marker to be present in the candidate file; the
section considered for one launch runs from that marker to the next launch
marker (a peer client's section) or to the end of the file. A stale FATAL line
lies before the marker and is never classified.

Windows records can be NUL padded or UTF-16LE, so all text is decoded centrally
and NUL bytes are removed before matching. Every read is bounded.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

# Redaction lives in its own module because bounded diagnostic excerpts elsewhere
# (compile/limit rejections) must quote user input under the same rule. Both names
# stay importable from this module for existing callers.
from .redaction import SECRET_RE, redact_secrets  # noqa: F401

# Structured codes follow the runtime convention (UPPER_SNAKE); the issue's
# operator-facing reason token is exposed alongside it.
LAUNCH_FAILURE_CODE = "CLIENT_STEAM_AUTH_EXHAUSTED"
LAUNCH_FAILURE_REASON = "client_steam_auth_exhausted"
# Distinctive fragments of the observed terminal line:
#   FATAL Failed to get Steam Auth Ticket for Web API! Too many Steam auth tickets may be pending.
STEAM_AUTH_FATAL_MARKER = "Failed to get Steam Auth Ticket"
STEAM_AUTH_EXHAUSTED_MARKER = "Too many Steam auth tickets"

LAUNCH_BLOCK_FILENAME = "client_launch_failure.json"
# Attribution scopes. Only SCOPE_CURRENT_LAUNCH may become a per-launch failure;
# host-wide observations and stale/peer records are reported without blocking a
# retry or claiming that a specific client failed.
SCOPE_CURRENT_LAUNCH = "current_launch"
SCOPE_HOST_WIDE_UNATTRIBUTED = "host_wide_unattributed"
SCOPE_STALE_OR_PEER = "stale_or_peer"
SCOPE_UNAVAILABLE = "unavailable"
SCOPE_UNATTRIBUTED = "unattributed"
# Bounded window a launch waits for already-visible terminal evidence.
DEFAULT_LAUNCH_PROBE_SECONDS = 3.0

# Recovery is operational guidance: restarting Steam releases the pending-ticket
# state, and an already connected client can be reused instead of relaunching.
RECOVERY_GUIDANCE = (
    "Restart Steam on the Windows host and wait for it to finish signing in, then "
    "clear the recorded launch failure before launching again; reuse an already "
    "connected client for further work whenever one exists."
)
RECOVERY_COMMAND = "runner.py client reset-launch-failure --reason '<what changed>'"

DEFAULT_MAX_SCAN_BYTES = 2 * 1024 * 1024
DEFAULT_MAX_LINES = 12
DEFAULT_LINE_CHARS = 512
DEFAULT_MAX_CANDIDATE_FILES = 8
# Windows and WSL read the same host clock, but a small slack keeps the
# modification-time guard from rejecting a log written during the launch.
DEFAULT_MTIME_SLACK_SECONDS = 5.0

MARKER_RE = re.compile(r"-nanos-session-([0-9a-fA-F]{8,64})")


def decode_log_bytes(data):
    """Decode a bounded Windows log record, tolerating UTF-16LE and NUL padding."""
    if not data:
        return ""
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        encoding = "utf-16-le" if data[:2] == b"\xff\xfe" else "utf-16-be"
        return data[2:].decode(encoding, errors="replace").replace("\x00", "")
    # UTF-16LE ASCII decodes to ASCII plus NUL bytes under UTF-8, so stripping
    # NUL bytes recovers both padded UTF-8 records and ASCII-range UTF-16.
    return data.decode("utf-8", errors="replace").replace("\x00", "")


def to_host_path(path):
    """Map a Windows drive path onto its WSL mount when the drive is mounted."""
    text = str(path)
    if len(text) >= 3 and text[1] == ":" and text[2] in "\\/":
        return "/mnt/" + text[0].lower() + text[2:].replace("\\", "/")
    return text


def _is_directory(path):
    """Directory probe that treats an inaccessible path as absent."""
    try:
        return Path(path).is_dir()
    except OSError:
        return False


def client_log_directory(environ=None):
    """Resolve the Nanos World client log directory without Windows interop.

    ``NANOS_CLIENT_LOG_DIR`` overrides discovery so operators and tests can point
    at an explicit directory. Otherwise ``LOCALAPPDATA`` and the mounted Windows
    user profiles are inspected, mirroring ``scripts/read_logs.py``. An
    inaccessible candidate is skipped, never treated as a launch failure.
    """
    environ = os.environ if environ is None else environ
    override = environ.get("NANOS_CLIENT_LOG_DIR")
    if override:
        return Path(to_host_path(override))
    appdata = environ.get("LOCALAPPDATA")
    if appdata:
        candidate = Path(to_host_path(appdata)) / "NanosWorld/Saved/Logs"
        if _is_directory(candidate):
            return candidate
    try:
        entries = sorted(Path("/mnt/c/Users").iterdir())
    except OSError:
        entries = []
    for entry in entries:
        candidate = entry / "AppData/Local/NanosWorld/Saved/Logs"
        if _is_directory(candidate):
            return candidate
    return Path(os.path.expanduser("~/AppData/Local/NanosWorld/Saved/Logs"))


def client_log_files(directory, limit=DEFAULT_MAX_CANDIDATE_FILES):
    """Candidate client logs: the active log plus the newest rotated names.

    A client log directory can hold hundreds of rotated sessions on a slow
    mounted filesystem, so only the active log and a bounded number of newest
    rotated names (Unreal timestamps sort chronologically) are considered. The
    run marker decides attribution, so a bounded candidate set can only reduce
    detection, never misattribute another launch's output.
    """
    directory = Path(directory)
    try:
        entries = list(directory.glob("NanosWorldCore*.log"))
    except OSError:
        return []
    active = [entry for entry in entries if entry.name == "NanosWorldCore.log"]
    rotated = sorted(
        (entry for entry in entries if entry.name != "NanosWorldCore.log"),
        key=lambda entry: entry.name,
        reverse=True,
    )[: max(0, int(limit))]
    files = []
    for entry in active + rotated:
        try:
            if entry.is_file():
                files.append(entry)
        except OSError:
            continue
    return files


def log_signature(directory):
    """Cheap change detector for the candidate log files in a directory."""
    signature = []
    for path in client_log_files(directory):
        try:
            stat = path.stat()
        except OSError:
            continue
        signature.append((str(path), stat.st_size, stat.st_mtime_ns))
    return tuple(signature)


def read_log_window(path, max_scan_bytes=DEFAULT_MAX_SCAN_BYTES):
    """Read a bounded tail window of one log file and decode it."""
    with Path(path).open("rb") as stream:
        size = os.fstat(stream.fileno()).st_size
        offset = max(0, size - max(0, int(max_scan_bytes)))
        stream.seek(offset)
        data = stream.read()
    return decode_log_bytes(data), {"offset": offset, "truncated_before": offset > 0}


def _next_section_start(text, index, run_id):
    """Start of the next peer launch's line; another client's output begins there."""
    for match in MARKER_RE.finditer(text, index):
        if match.group(1).lower() != str(run_id).lower():
            return text.rfind("\n", 0, match.start()) + 1
    return None


def _launch_sections(text, run_id, marker):
    """Every section of this launch, oldest first, one per recorded marker."""
    sections = []
    for match in re.finditer(re.escape(marker), text):
        start = text.rfind("\n", 0, match.start()) + 1
        next_start = _next_section_start(text, match.end(), run_id)
        end = len(text) if next_start is None else next_start
        sections.append({"start": start, "end": end, "text": text[start:end]})
    return sections


def _bounded_lines(text, max_lines=DEFAULT_MAX_LINES, max_chars=DEFAULT_LINE_CHARS):
    lines = [
        redact_secrets(line.strip()[:max_chars])
        for line in str(text).splitlines()
        if line.strip()
    ]
    return lines[-max_lines:]


def attribute_launch_log(
    directory,
    run_id,
    spawn_time,
    *,
    max_scan_bytes=DEFAULT_MAX_SCAN_BYTES,
    max_lines=DEFAULT_MAX_LINES,
    mtime_slack=DEFAULT_MTIME_SLACK_SECONDS,
):
    """Return the bounded log section attributed to one launch.

    Attribution needs the launch marker inside the file and a modification time
    at or after the spawn time (minus a small clock slack). The section ends at
    the next peer launch marker, so a peer's FATAL stays outside this launch's
    evidence. Files without the marker are reported, never guessed at. The
    returned ``_text`` is the attributed section itself and is not persisted.
    """
    directory = Path(directory)
    evidence = {
        "attributed": False,
        "run_id": run_id,
        "spawn_time": spawn_time,
        "directory": str(directory),
        "marker": "-nanos-session-" + str(run_id),
        "candidates": [],
    }
    files = client_log_files(directory)
    if not files:
        evidence["reason"] = "client_log_unavailable"
        evidence["scope"] = SCOPE_UNAVAILABLE
        return evidence
    best = None
    host_wide = []
    stale_or_peer = []
    for path in files:
        record = {"path": str(path)}
        try:
            stat = path.stat()
        except OSError as error:
            record.update(status="unreadable", detail=redact_secrets(error))
            evidence["candidates"].append(record)
            continue
        record.update(size=stat.st_size, modified=stat.st_mtime)
        if not stat.st_size:
            record["status"] = "empty"
            evidence["candidates"].append(record)
            continue
        if stat.st_mtime < spawn_time - mtime_slack:
            record["status"] = "stale"
            evidence["candidates"].append(record)
            stale_or_peer.append(
                {
                    "path": str(path),
                    "status": "stale",
                    "attribution": "excluded",
                    "modified": stat.st_mtime,
                    "detail": (
                        "Client log was last modified before this launch's spawn "
                        "time; its records cannot belong to this launch."
                    ),
                }
            )
            continue
        try:
            text, window = read_log_window(path, max_scan_bytes)
        except OSError as error:
            record.update(status="unreadable", detail=redact_secrets(error))
            evidence["candidates"].append(record)
            continue
        sections = _launch_sections(text, run_id, evidence["marker"])
        classified_text = classify_launch_failure(text)
        if not sections:
            record["status"] = "marker_absent"
            record["truncated_before"] = window["truncated_before"]
            peer_marker = MARKER_RE.search(text) is not None
            if classified_text and peer_marker:
                # The file carries another launch's marker but not this one.
                # The FATAL may belong to that peer; never call it host-wide.
                record["scope"] = SCOPE_STALE_OR_PEER
                stale_or_peer.append(
                    {
                        "path": str(path),
                        "modified": stat.st_mtime,
                        "size": stat.st_size,
                        "status": "peer_marker_only",
                        "attribution": "excluded",
                        "code": classified_text["code"],
                        "reason": classified_text["reason"],
                        "matched": classified_text["matched"],
                        "excerpt": _bounded_lines(text, max_lines=max_lines),
                        "detail": (
                            "A fresh client log contains another launch's run "
                            "marker and the exhaustion FATAL, but not this "
                            "launch's marker; the record is peer data and is not "
                            "attributed to this launch."
                        ),
                    }
                )
            elif classified_text and not window["truncated_before"]:
                record["scope"] = SCOPE_HOST_WIDE_UNATTRIBUTED
                host_wide.append(
                    {
                        "path": str(path),
                        "modified": stat.st_mtime,
                        "size": stat.st_size,
                        "status": "marker_absent",
                        "attribution": SCOPE_HOST_WIDE_UNATTRIBUTED,
                        "code": classified_text["code"],
                        "reason": classified_text["reason"],
                        "matched": classified_text["matched"],
                        "excerpt": _bounded_lines(text, max_lines=max_lines),
                        "detail": (
                            "Steam auth-ticket exhaustion was observed in a fresh "
                            "client log, but this launch's run marker is absent, so "
                            "it is not safe to attribute it to this launch. "
                            + classified_text["matched"][0]
                        ),
                        "recovery": RECOVERY_GUIDANCE,
                    }
                )
            elif classified_text:
                # The bounded scan window starts after the record that could
                # carry this launch's marker, so absence here is not evidence of
                # a host-wide condition.
                record["scope"] = SCOPE_UNATTRIBUTED
            evidence["candidates"].append(record)
            continue
        newest = sections[-1]
        record.update(
            status="attributed",
            marker_offset=newest["start"],
            section_end=newest["end"],
            truncated_before=window["truncated_before"],
            section_lines=len(newest["text"].splitlines()),
        )
        evidence["candidates"].append(record)
        if classified_text and not any(
            classify_launch_failure(section["text"]) for section in sections
        ):
            # The exhaustion text is outside every section carrying this launch's
            # marker: it belongs to an older record before the marker or to a
            # peer section after the next marker.
            stale_or_peer.append(
                {
                    "path": str(path),
                    "status": "outside_current_section",
                    "attribution": "excluded",
                    "modified": stat.st_mtime,
                    "code": classified_text["code"],
                    "reason": classified_text["reason"],
                    "matched": classified_text["matched"],
                    "excerpt": _bounded_lines(text, max_lines=max_lines),
                    "detail": (
                        "The exhaustion FATAL is outside this launch's run-marker "
                        "section (a stale or peer record); it is not attributed "
                        "to this launch."
                    ),
                }
            )
        candidate = {
            "order": (newest["start"], stat.st_mtime_ns),
            "path": str(path),
            "size": stat.st_size,
            "modified": stat.st_mtime,
            "sections": sections,
            "truncated_before": window["truncated_before"],
        }
        if best is None or candidate["order"] > best["order"]:
            best = candidate
    host_wide.sort(key=lambda item: item.get("modified") or 0, reverse=True)
    if best is None:
        evidence["reason"] = "no_attributed_log"
        if host_wide:
            evidence["scope"] = SCOPE_HOST_WIDE_UNATTRIBUTED
            evidence["host_wide"] = host_wide[0]
            evidence["host_wide_candidates"] = host_wide
        elif stale_or_peer:
            evidence["scope"] = SCOPE_STALE_OR_PEER
            evidence["stale_or_peer"] = stale_or_peer[0]
            evidence["stale_or_peer_candidates"] = stale_or_peer
        else:
            evidence["scope"] = SCOPE_UNATTRIBUTED
        return evidence
    newest = best["sections"][-1]
    current_failure = any(
        classify_launch_failure(section["text"]) for section in best["sections"]
    )
    if current_failure:
        scope = SCOPE_CURRENT_LAUNCH
    elif host_wide:
        scope = SCOPE_HOST_WIDE_UNATTRIBUTED
    elif stale_or_peer:
        scope = SCOPE_STALE_OR_PEER
    else:
        scope = SCOPE_UNATTRIBUTED
    evidence.update(
        attributed=True,
        reason="run_marker",
        scope=scope,
        path=best["path"],
        size=best["size"],
        modified=best["modified"],
        section_start=newest["start"],
        section_end=newest["end"],
        truncated_before=best["truncated_before"],
        excerpt=_bounded_lines(newest["text"], max_lines=max_lines),
        fatal_lines=_bounded_lines(
            "\n".join(
                line for line in newest["text"].splitlines() if "FATAL" in line.upper()
            ),
            max_lines=max_lines,
        ),
        _text=newest["text"],
        _sections=best["sections"],
        _max_lines=max_lines,
    )
    if host_wide:
        evidence["host_wide"] = host_wide[0]
    if stale_or_peer:
        evidence["stale_or_peer"] = stale_or_peer[0]
    return evidence


def classify_launch_failure(text):
    """Classify a launch-scoped excerpt, or return None when it is not terminal.

    Only the Steam auth-ticket exhaustion condition is classified; other FATAL
    lines stay visible as evidence without claiming a distinct reason.
    """
    lines = [line.strip() for line in str(text).splitlines() if line.strip()]
    fatal = [line for line in lines if "FATAL" in line.upper()]
    if not fatal:
        return None
    exhausted = [
        line for line in fatal if STEAM_AUTH_EXHAUSTED_MARKER.lower() in line.lower()
    ]
    if exhausted:
        matched = exhausted
    else:
        body = "\n".join(lines).lower()
        if (
            STEAM_AUTH_EXHAUSTED_MARKER.lower() not in body
            or STEAM_AUTH_FATAL_MARKER.lower() not in body
        ):
            return None
        matched = fatal
    matched = [redact_secrets(line[:DEFAULT_LINE_CHARS]) for line in matched]
    return {
        "code": LAUNCH_FAILURE_CODE,
        "reason": LAUNCH_FAILURE_REASON,
        "detail": (
            "Client launch failed to obtain a Steam auth ticket ("
            + matched[0]
            + "). "
            + RECOVERY_GUIDANCE
        ),
        "matched": matched,
    }


def classify_attributed(evidence):
    """Classify an attributed launch-log mapping from ``attribute_launch_log``.

    Sections are inspected newest first; the returned mapping names the section
    that matched so callers can report its exact bounds and excerpt.
    """
    if not isinstance(evidence, dict) or not evidence.get("attributed"):
        return None
    sections = evidence.get("_sections") or [
        {
            "start": evidence.get("section_start"),
            "end": evidence.get("section_end"),
            "text": evidence.get("_text", ""),
        }
    ]
    for section in reversed(sections):
        classified = classify_launch_failure(section.get("text", ""))
        if classified:
            return {**classified, "section": section}
    return None


def compose_launch_failure(evidence):
    """Build the structured, persistable failure record for attributed evidence."""
    classified = classify_attributed(evidence)
    if not classified:
        return None
    section = classified.pop("section")
    max_lines = evidence.get("_max_lines", DEFAULT_MAX_LINES)
    return {
        **classified,
        "run_id": evidence.get("run_id"),
        "spawn_time": evidence.get("spawn_time"),
        "scope": SCOPE_CURRENT_LAUNCH,
        "attribution": "run_id_section",
        "log": {
            "path": evidence.get("path"),
            "size": evidence.get("size"),
            "modified": evidence.get("modified"),
            "section_start": section.get("start"),
            "section_end": section.get("end"),
            "truncated_before": evidence.get("truncated_before"),
        },
        "excerpt": _bounded_lines(section.get("text", ""), max_lines=max_lines),
        "fatal_lines": _bounded_lines(
            "\n".join(
                line
                for line in section.get("text", "").splitlines()
                if "FATAL" in line.upper()
            ),
            max_lines=max_lines,
        ),
        "recovery": RECOVERY_GUIDANCE,
    }


def launch_failure_evidence(
    directory,
    run_id,
    spawn_time,
    *,
    max_scan_bytes=DEFAULT_MAX_SCAN_BYTES,
    max_lines=DEFAULT_MAX_LINES,
    mtime_slack=DEFAULT_MTIME_SLACK_SECONDS,
):
    """Attribute one launch's log section and classify it in a single call."""
    evidence = attribute_launch_log(
        directory,
        run_id,
        spawn_time,
        max_scan_bytes=max_scan_bytes,
        max_lines=max_lines,
        mtime_slack=mtime_slack,
    )
    return compose_launch_failure(evidence)
