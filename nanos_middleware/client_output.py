"""Attributed client-originated output: retention, bounded paging, truncation.

Three different things are easily confused, and only two of them reach this
process:

* **collected evaluation return values** -- a correlated ``client_lua_run``
  request returns one entry per addressed client inside the command report.
  This is the exact-attribution path: the report names the player ID that
  answered, so the value belongs to that player.
* **bridge-forwarded client output** -- the in-game middleware bridge echoes a
  few client-originated lines into the server console (``ClientLuaResult ...``
  for evaluation returns and ``Client runtime error from <name> (ID: n):``
  blocks for forwarded errors). Those lines are parsed from the owned server
  log; attribution is the echoed player ID and the source is a log echo. Raw
  client ``Console.Log`` lines are *not* forwarded by the middleware bridge --
  that is ``clogs-bridge``'s job.
* **native Windows client logs** -- Unreal Engine files on the host filesystem.
  They are machine-global, frequently buffered, rotated or NUL padded, and
  cannot be attributed to one client. ``scripts/read_logs.py`` reads them and
  labels them ``unqualified_global``; they are never per-client evidence.

The in-game bridge bounds one client entry before transmission
(:data:`CLIENT_ENTRY_BYTE_LIMIT`) and reports a single composite ``truncated``
flag. This module marks truncation on each client entry, retains whatever text
was actually received, and pages it with the same cursor shape as
``Runtime.read_log_page``. Text that was never transmitted is reported as not
captured instead of being presented as complete.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
from pathlib import Path

from .commands import is_stamped

#: UTF-8 bytes the in-game bridge retains per client entry before it reports a
#: single composite truncation flag (``BoundedText(result, 512)``).
CLIENT_ENTRY_BYTE_LIMIT = 512
CLIENT_ENTRY_CHAR_LIMIT = CLIENT_ENTRY_BYTE_LIMIT  # Compatibility alias.
#: Bytes the client transports per reply before the bridge sees it.
CLIENT_REPLY_BYTE_LIMIT = 8192
#: Marker the bridge appends to a client error entry it had to cut.
TRUNCATION_MARKER = " [truncated]"
#: Retained ``client_lua_run`` probe records per runtime context.
PROBE_RETENTION = 32
#: Bytes after which the live channel artifact is rotated instead of grown.
CHANNEL_BYTE_LIMIT = 4 * 1024 * 1024
#: Upper bound for one page, mirroring ``Runtime.read_log_page``.
MAX_PAGE_BYTES = 1024 * 1024
#: Upper bound for one incremental server-log scan.
MAX_SCAN_BYTES = 8 * 1024 * 1024
#: Upper bound for one forwarded client diagnostic block.
MAX_BLOCK_LINES = 40
#: Upper bound for the entry list in one published view (the artifact keeps all).
MAX_DOCUMENT_ENTRIES = 64

CURSOR_KEYS = frozenset({"run_id", "artifact", "inode", "offset"})

CLIENT_LUA_RESULT_RE = re.compile(
    r"ClientLuaResult (?P<request>[0-9a-fA-F]{32}) player=(?P<player>\d+) "
    r"ok=(?P<ok>true|false) (?P<body>\{.*\})\s*$"
)
ENGINE_PREFIX_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\s+"
    r"(?:S_ERR|S_WARN|SCRIPT|INFO|WARNING|ERROR|LOG)\s+(?:\[middleware\]\s*)?"
)
CLIENT_BLOCK_HEADER_RE = re.compile(
    r"^(?P<label>Client (?:runtime|load|reload) error|Expected client diagnostic) "
    r"from (?P<name>.*) \(ID: (?P<player>\d+)\):\s*$"
)
BOUNDARY_RE = re.compile(
    r"^(?:\[middleware\]|SUCCESS |S_ERR|S_WARN|CONSOLE:|Executing:|\[echo\]|"
    r"LogInit:|LogStreaming:|COMMAND_BEGIN |COMMAND_END |\[\d{4}\.\d{2}\.\d{2}-)"
)


class UnretainedArtifact(Exception):
    """The referenced client output bytes are no longer retrievable.

    Raised for an unknown, pruned, rotated or truncated artifact. The runtime
    API maps it to its own ``RuntimeError`` so callers never receive output from
    another session or client in place of the requested page.
    """


def strip_nul_padding(text):
    """Remove NUL padding and report how many characters were dropped.

    A host log can be padded with NUL bytes after a rotation or a crash. Those
    zeros are holes, not captured records, so callers must report them instead
    of presenting the padded text as complete.
    """
    count = text.count("\x00")
    if not count:
        return text, 0
    return text.replace("\x00", ""), count


def mark_truncation(
    text, *, composite_truncated=False, nul_removed=0, entry_bound=True
):
    """Return ``(truncated, evidence, detail)`` for one retained client entry.

    ``truncated`` is ``True`` when the retained text is provably incomplete,
    ``False`` when the entry is provably complete, and ``None`` when
    completeness cannot be established. ``None`` must never be read as
    "captured everything".
    """
    if TRUNCATION_MARKER in text:
        return (
            True,
            "truncation_marker",
            "The bridge appended its truncation marker; the omitted text was never transmitted.",
        )
    if nul_removed:
        return (
            True,
            "nul_padded_record",
            "The record was NUL padded; the padding was dropped and is not captured output.",
        )
    # A cut through a four-byte code point can trim up to three bytes.
    if entry_bound and len(text.encode("utf-8")) >= CLIENT_ENTRY_BYTE_LIMIT - 3:
        return (
            None,
            "at_or_above_bridge_entry_limit",
            "The entry reached the "
            f"{CLIENT_ENTRY_BYTE_LIMIT}-byte bridge bound (including UTF-8 boundary trimming); it may have been "
            "cut and the bridge does not mark it.",
        )
    if composite_truncated:
        return (
            None,
            "unattributed_composite_flag",
            "The composite reply reported truncation but named no entry; this entry cannot be proven complete.",
        )
    return False, "within_bridge_entry_limit", "The entry is below the bridge bound."


def truncation_summary(entries):
    """Summarize per-entry truncation without claiming missing text was read."""
    proven = [entry for entry in entries if entry.get("truncated") is True]
    possible = [entry for entry in entries if entry.get("truncated") is None]
    if proven:
        detail = (
            "Truncated client entries were retained up to the transmitted bound; "
            "the omitted text was never transmitted and is not captured."
        )
    elif possible:
        detail = (
            "Some client entries cannot be proven complete; their omitted text is "
            "not captured. Re-run the probe with bounded output."
        )
    else:
        detail = "Every retained client entry is below the bridge bound."
    return {
        "any": bool(proven or possible),
        "proven": bool(proven),
        "possible": bool(possible),
        "detail": detail,
    }


def parse_client_lua_result(line):
    """Parse a bridge ``ClientLuaResult`` echo line, or return ``None``.

    NUL padding is removed before parsing and reported, so a padded record is
    marked incomplete instead of being presented as captured output.
    """
    line, nul_removed = strip_nul_padding(line)
    match = CLIENT_LUA_RESULT_RE.search(line)
    if not match:
        return None
    try:
        body = json.loads(match["body"])
    except ValueError:
        return None
    if not isinstance(body, dict):
        return None
    return {
        "request_id": match["request"].lower(),
        "player": int(match["player"]),
        "ok": match["ok"] == "true",
        "output": body.get("output") if isinstance(body.get("output"), str) else "",
        "nul_removed": nul_removed,
    }


def client_blocks(lines):
    """Return attributed entries for bridge-forwarded client diagnostic blocks.

    Attribution is the player ID echoed by the forwarder. Bodies are heuristic
    server-log echoes: a block ends at a recognized framework line, at the next
    client record, or at :data:`MAX_BLOCK_LINES`. NUL padding is removed and
    reported per block.
    """
    blocks = []
    index = 0
    cleaned = [strip_nul_padding(line) for line in lines]
    while index < len(cleaned):
        header = CLIENT_BLOCK_HEADER_RE.match(
            ENGINE_PREFIX_RE.sub("", cleaned[index][0])
        )
        if not header:
            index += 1
            continue
        body = [cleaned[index][0]]
        nul_removed = cleaned[index][1]
        cursor = index + 1
        while cursor < len(cleaned) and len(body) < MAX_BLOCK_LINES:
            candidate, nul = cleaned[cursor]
            if (
                CLIENT_BLOCK_HEADER_RE.match(ENGINE_PREFIX_RE.sub("", candidate))
                or BOUNDARY_RE.match(candidate)
                or is_stamped(candidate)
            ):
                break
            if not candidate.strip():
                break
            body.append(candidate)
            nul_removed += nul
            cursor += 1
        boundary = cursor < len(cleaned)
        blocks.append(
            {
                "player": int(header["player"]),
                "player_name": header["name"],
                "origin": "bridge_forwarded_expected"
                if header["label"].startswith("Expected")
                else "bridge_forwarded_error",
                "label": header["label"],
                "text": "\n".join(body),
                "line": index,
                "boundary": "line" if boundary else "end_of_scan",
                "line_limit_hit": len(body) >= MAX_BLOCK_LINES,
                "nul_removed": nul_removed,
            }
        )
        index = max(cursor, index + 1)
    return blocks


def attribute_lines(text):
    """Yield attributed client entries from newly scanned server log lines."""
    lines = text.splitlines()
    blocks = {block["line"]: block for block in client_blocks(lines)}
    for index, line in enumerate(lines):
        block = blocks.get(index)
        if block is not None:
            truncated, evidence, detail = mark_truncation(
                block["text"], entry_bound=False, nul_removed=block["nul_removed"]
            )
            if block["line_limit_hit"]:
                detail = (
                    detail
                    + f" The block hit the {MAX_BLOCK_LINES}-line echo bound; later lines are not attributed to this client."
                )
            yield {
                "origin": block["origin"],
                "player": block["player"],
                "player_name": block["player_name"],
                "text": block["text"],
                "truncated": truncated,
                "truncation_evidence": evidence,
                "detail": detail,
                "block_boundary": block["boundary"],
            }
            continue
        parsed = parse_client_lua_result(line)
        if parsed is not None:
            output, embedded_nul = strip_nul_padding(parsed["output"])
            truncated, evidence, detail = mark_truncation(
                output, nul_removed=parsed["nul_removed"] + embedded_nul
            )
            yield {
                "origin": "evaluation_return",
                "player": parsed["player"],
                "player_name": None,
                "request_id": parsed["request_id"],
                "ok": parsed["ok"],
                "text": strip_nul_padding(line)[0].strip(),
                "truncated": truncated,
                "truncation_evidence": evidence,
                "detail": detail,
            }


class ClientOutputStore:
    """Per-context retention for attributed client output.

    The store owns one directory under the runtime state directory. Records are
    listed in ``index.json``; artifact files hold the retained text and are the
    only files :meth:`page` will open, so a cursor can never address arbitrary
    paths. Retention is bounded (:data:`PROBE_RETENTION` probes, one live
    channel generation), and a cursor whose artifact was pruned is refused
    instead of silently served from another session.

    Artifacts and the index are created mode 0600 inside the account-private
    state directory. Exactly one owning runtime process writes a state
    directory: the index is replaced atomically, and a second concurrent writer
    would lose the other's index update even though appends stay intact.
    """

    def __init__(self, directory, *, retention=PROBE_RETENTION):
        self.directory = Path(directory)
        self.retention = retention
        self._lock = threading.Lock()
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.index_path = self.directory / "index.json"

    # -- index ---------------------------------------------------------
    def _load(self):
        try:
            data = json.loads(self.index_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = None
        if not isinstance(data, dict):
            data = {}
        channel = data.get("channel")
        probes = data.get("probes")
        return {
            "version": 1,
            "channel": channel if isinstance(channel, dict) else {},
            "probes": probes if isinstance(probes, list) else [],
        }

    def _save(self, index):
        tmp = self.index_path.with_name(
            self.index_path.name + "." + os.urandom(6).hex() + ".tmp"
        )
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            json.dump(index, file)
            file.flush()
            os.fsync(file.fileno())
        os.replace(tmp, self.index_path)

    def _artifact_path(self, name):
        if not isinstance(name, str) or not name or Path(name).name != name:
            raise ValueError("Client output artifact must be a plain file name")
        return self.directory / name

    def _append(self, name, text):
        """Append retained text privately and return ``(byte_start, byte_end)``.

        The artifact holds exactly the bytes this process received, so the write is
        a raw ``os.write`` of the UTF-8 encoding. It must never go through a text
        stream, which would translate newlines on Windows and break both the cursor
        offsets and the promise that paging reproduces the received text.
        """
        data = text.encode("utf-8")
        fd = os.open(
            self._artifact_path(name),
            os.O_WRONLY | os.O_CREAT | os.O_APPEND,
            0o600,
        )
        _set_binary(fd)
        try:
            start = os.lseek(fd, 0, os.SEEK_END)
            written = 0
            while written < len(data):
                written += os.write(fd, data[written:])
        finally:
            os.close(fd)
        return start, start + len(data)

    def _prune(self, index):
        while len(index["probes"]) > self.retention:
            oldest = index["probes"].pop(0)
            artifact = oldest.get("artifact")
            if isinstance(artifact, str) and Path(artifact).name == artifact:
                try:
                    (self.directory / artifact).unlink()
                except OSError:
                    pass

    def _drop_foreign_session(self, index, run_id):
        """Refuse to mix another session's channel into this run."""
        channel = index.get("channel") or {}
        if channel.get("run_id") and channel["run_id"] != run_id:
            artifact = channel.get("artifact")
            if isinstance(artifact, str) and Path(artifact).name == artifact:
                try:
                    (self.directory / artifact).unlink()
                except OSError:
                    pass
            index["channel"] = {}

    # -- writing -------------------------------------------------------
    def retain_probe(
        self,
        *,
        run_id,
        request_id,
        command,
        target,
        clients,
        composite_truncated=False,
        composite_output="",
    ):
        """Retain one correlated client probe and mark each entry's truncation.

        ``clients`` are the report entries as received (``player``, ``ok``,
        ``output``, ``code``). The returned record is the retained view: the
        artifact keeps exactly the text this process received, and each entry
        states whether that text is complete.
        """
        if not isinstance(run_id, str) or not run_id:
            raise ValueError("Client output retention requires a session run id")
        with self._lock:
            index = self._load()
            self._drop_foreign_session(index, run_id)
            artifact = f"probe-{_token(request_id)}.log"
            try:
                self._artifact_path(artifact).unlink()
            except OSError:
                pass
            command_text, command_nul = strip_nul_padding(str(composite_output or ""))
            retained = [
                self._append_entry(
                    artifact,
                    origin="command_output",
                    text=command_text,
                    client=None,
                    ok=None,
                    code=None,
                    composite_truncated=composite_truncated,
                    nul_removed=command_nul,
                )
            ]
            for raw in clients or []:
                if not isinstance(raw, dict):
                    continue
                text, nul = strip_nul_padding(str(raw.get("output") or ""))
                retained.append(
                    self._append_entry(
                        artifact,
                        origin="evaluation_return",
                        text=text,
                        client={
                            "player": raw.get("player")
                            if type(raw.get("player")) is int
                            else None,
                            "player_name": raw.get("player_name")
                            if isinstance(raw.get("player_name"), str)
                            else None,
                            "process_attribution": "unavailable",
                        },
                        ok=raw.get("ok") if type(raw.get("ok")) is bool else None,
                        code=raw.get("code")
                        if isinstance(raw.get("code"), str)
                        else None,
                        composite_truncated=composite_truncated,
                        nul_removed=nul,
                    )
                )
            record = {
                "kind": "probe",
                "run_id": run_id,
                "request_id": request_id,
                "command": command,
                "target": target,
                "artifact": artifact,
                "created_at": time.time(),
                "bytes": max((entry["byte_end"] for entry in retained), default=0),
                "entries": retained,
                "truncation": truncation_summary(retained),
                "composite_truncated": bool(composite_truncated),
                "not_captured": _not_captured(retained),
                "source": "correlated_command_report",
            }
            index["probes"].append(record)
            self._prune(index)
            self._save(index)
            return record

    def _append_entry(
        self,
        artifact,
        *,
        origin,
        text,
        client,
        ok,
        code,
        composite_truncated,
        nul_removed,
    ):
        # Captured engine output is normalised to LF once, here, so the retained
        # text, its digest and every length derived from it are identical on every
        # platform; nothing downstream reasons about the capture's newlines.
        text = text.replace("\r\n", "\n")
        truncated, evidence, detail = mark_truncation(
            text,
            composite_truncated=composite_truncated,
            nul_removed=nul_removed,
            entry_bound=origin == "evaluation_return",
        )
        start, end = self._append(artifact, text + ("\n" if text else ""))
        return {
            "origin": origin,
            "client": client,
            "ok": ok,
            "code": code,
            "byte_start": start,
            "byte_end": end - (1 if text else 0),
            "retained_bytes": len(text.encode("utf-8")),
            "digest": _digest(text),
            "truncated": truncated,
            "truncation_evidence": evidence,
            "detail": detail,
            "remainder": _remainder(truncated),
        }

    def refresh_channel(self, *, run_id, source):
        """Append newly available attributed client lines from the server log.

        Returns the channel record. Absence of forwarded lines is reported as
        ``not_observed``; it is never presented as proof that a client produced
        no output.
        """
        with self._lock:
            index = self._load()
            self._drop_foreign_session(index, run_id)
            channel = index.get("channel") or {}
            if not channel.get("artifact"):
                channel = {
                    "kind": "channel",
                    "run_id": run_id,
                    "artifact": f"channel-{_token(run_id)}.log",
                    "entries": [],
                    "generation": 1,
                    "created_at": time.time(),
                    "scan": {},
                }
            scan = dict(channel.get("scan") or {})
            for key in (
                "rotations",
                "nul_removed",
                "scanned_bytes",
                "evaluation_returns",
                "bridge_forwarded",
            ):
                scan[key] = int(scan.get(key) or 0)
            scan["inaccessible"] = None
            scan["source"] = str(source) if source else None
            text, scan, rotated = _scan_source(scan, source)
            if rotated:
                # A replaced log is a new source generation: it is scanned from the
                # start, the entries that described the replaced bytes are dropped so
                # two sources are never mixed, and the cursor of the old artifact is
                # refused because the bytes it described are gone.
                scan = self._rotate_channel(channel, scan)
            entries = list(channel.get("entries") or [])
            try:
                size = self._artifact_path(channel["artifact"]).stat().st_size
            except OSError:
                size = 0
            if size > CHANNEL_BYTE_LIMIT:
                scan = self._rotate_channel(channel, scan)
                entries = []
            for parsed in attribute_lines(text):
                entry = self._channel_entry(channel["artifact"], parsed)
                if _duplicate(entries, entry):
                    continue
                entries.append(entry)
                if parsed["origin"] == "evaluation_return":
                    scan["evaluation_returns"] += 1
                else:
                    scan["bridge_forwarded"] += 1
            try:
                size = self._artifact_path(channel["artifact"]).stat().st_size
            except OSError:
                size = 0
            channel.update(
                entries=entries,
                scan=scan,
                bytes=size,
                observed=_observed_sources(scan),
                not_captured=[
                    "Raw client Console.Log lines are not forwarded by the middleware bridge.",
                    "Native Windows client logs are host files and are never per-client evidence.",
                    "Bytes rotated away with an older channel generation are not retrievable.",
                ],
            )
            index["channel"] = channel
            self._save(index)
            return channel

    def _channel_entry(self, artifact, parsed):
        start, end = self._append(artifact, parsed["text"] + "\n")
        return {
            "origin": parsed["origin"],
            "client": {
                "player": parsed["player"],
                "player_name": parsed.get("player_name"),
                "process_attribution": "unavailable",
            },
            "request_id": parsed.get("request_id"),
            "ok": parsed.get("ok"),
            "byte_start": start,
            "byte_end": end - 1,
            "retained_bytes": len(parsed["text"].encode("utf-8")),
            "digest": _digest(parsed["text"]),
            "truncated": parsed["truncated"],
            "truncation_evidence": parsed["truncation_evidence"],
            "detail": parsed["detail"],
            "remainder": _remainder(parsed["truncated"]),
            "block_boundary": parsed.get("block_boundary"),
            "attribution_source": "server_log_echo",
        }

    def _rotate_channel(self, channel, scan):
        """Start a new channel generation; rotated-away bytes are not claimed."""
        old = channel.get("artifact")
        if isinstance(old, str) and Path(old).name == old:
            try:
                (self.directory / old).unlink()
            except OSError:
                pass
        generation = int(channel.get("generation") or 1) + 1
        channel["generation"] = generation
        channel["artifact"] = f"channel-{_token(channel['run_id'])}-g{generation}.log"
        channel["entries"] = []
        channel["rotated_at"] = time.time()
        scan = dict(scan)
        scan["rotations"] = int(scan.get("rotations") or 0) + 1
        channel["scan"] = scan
        return scan

    # -- reading -------------------------------------------------------
    def records(self):
        """Retained probe summaries, newest first."""
        return list(reversed(self._load()["probes"]))

    def channel(self):
        """The live channel record, or ``None`` when nothing was scanned yet."""
        channel = self._load()["channel"]
        return channel or None

    def find(self, artifact):
        """Return the retained record for an artifact, or ``None``."""
        index = self._load()
        channel = index["channel"]
        if channel.get("artifact") == artifact:
            return channel
        for record in index["probes"]:
            if record.get("artifact") == artifact:
                return record
        return None

    def select_probe(self, *, run_id, player=None, request_id=None):
        """Newest retained probe for the session, optionally by exact client."""
        for record in reversed(self._load()["probes"]):
            if record.get("run_id") != run_id:
                continue
            if request_id is not None and record.get("request_id") != request_id:
                continue
            if player is not None and not any(
                (entry.get("client") or {}).get("player") == player
                for entry in record.get("entries") or []
            ):
                continue
            return record
        return None

    def read(self, cursor, max_bytes):
        """Validate a cursor and return ``(record, page)`` for its artifact."""
        if not isinstance(cursor, dict) or set(cursor) != CURSOR_KEYS:
            raise ValueError(
                "Expected a client output cursor with run_id, artifact, inode and offset"
            )
        if not isinstance(cursor["run_id"], str) or not isinstance(
            cursor["artifact"], str
        ):
            raise ValueError("Cursor run_id and artifact must be strings")
        if (
            not cursor["artifact"]
            or Path(cursor["artifact"]).name != cursor["artifact"]
        ):
            raise ValueError("Cursor artifact must be a plain retained file name")
        for key in ("inode", "offset"):
            if (
                isinstance(cursor[key], bool)
                or not isinstance(cursor[key], int)
                or cursor[key] < 0
            ):
                raise ValueError(f"Cursor {key} must be a non-negative integer")
        record = self.find(cursor["artifact"])
        if record is None:
            raise UnretainedArtifact(
                "Client output artifact is not retained for this session"
            )
        if record.get("run_id") != cursor["run_id"]:
            raise ValueError("Client output cursor belongs to a different session")
        return record, self.page(record, cursor=cursor, max_bytes=max_bytes)

    def page(self, record, *, cursor=None, max_bytes=65536, head=False):
        """Read a bounded page of one retained artifact.

        Mirrors ``Runtime.read_log_page``: an explicit cursor continues from its
        byte offset, an initial read is a bounded tail unless ``head`` asks for
        the beginning of a freshly retained record.
        """
        if (
            isinstance(max_bytes, bool)
            or not isinstance(max_bytes, int)
            or not 1 <= max_bytes <= MAX_PAGE_BYTES
        ):
            raise ValueError("max_bytes must be an integer between 1 and 1048576")
        path = self._artifact_path(record["artifact"])
        try:
            with path.open("rb") as file:
                stat = os.fstat(file.fileno())
                if cursor is not None:
                    if (
                        cursor["inode"] != stat.st_ino
                        or cursor["offset"] > stat.st_size
                    ):
                        raise UnretainedArtifact(
                            "Client output artifact was rotated or truncated"
                        )
                    offset = cursor["offset"]
                else:
                    offset = 0 if head else max(0, stat.st_size - max_bytes)
                file.seek(offset)
                data = file.read(min(max_bytes, max(0, stat.st_size - offset)))
        except FileNotFoundError:
            if cursor is not None:
                raise UnretainedArtifact("Client output artifact is missing") from None
            return {
                "output": "",
                "cursor": None,
                "truncated_before": False,
                "has_more": False,
                "unavailable": "Client output artifact is missing",
            }
        next_offset = offset + len(data)
        return {
            "output": data.decode("utf-8", errors="replace"),
            "cursor": {
                "run_id": record["run_id"],
                "artifact": record["artifact"],
                "inode": stat.st_ino,
                "offset": next_offset,
            },
            "truncated_before": offset > 0,
            "has_more": next_offset < stat.st_size,
        }


def _digest(text):
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()[:16]


def _token(value):
    """Filesystem-safe token for a request or run identifier."""
    text = re.sub(r"[^0-9a-zA-Z_.-]", "-", str(value or "unknown"))
    return text[:96] or "unknown"


def _remainder(truncated):
    if truncated is True:
        return "not_transmitted"
    if truncated is None:
        return "unknown"
    return "complete"


def _not_captured(entries):
    """Explicit list of what this retention does not and cannot contain."""
    notes = [
        "Raw client Console.Log lines are not forwarded by the middleware bridge; only error-level client output is echoed into the server log.",
        "Native Windows client logs are host files, are not attributed to a player and are read separately (scripts/read_logs.py --target client).",
    ]
    client_entries = [
        entry for entry in entries if entry.get("origin") == "evaluation_return"
    ]
    incomplete = [
        entry for entry in client_entries if entry.get("truncated") is not False
    ]
    if incomplete:
        notes.append(
            "Client entry text beyond what the bridge transmitted was never "
            "transmitted to this process and is not captured (per-entry bound: "
            f"{CLIENT_ENTRY_CHAR_LIMIT} characters); re-run the probe with bounded "
            "output or stage the value in a package file."
        )
    if any(
        entry.get("truncation_evidence") == "unattributed_composite_flag"
        for entry in incomplete
    ):
        notes.append(
            "The composite reply reported truncation without naming the affected entry, so no entry can be proven complete."
        )
    if any(
        entry.get("origin") == "command_output" and entry.get("truncated") is not False
        for entry in entries
    ):
        notes.append(
            "The command report's own output buffer was cut by its report bound; earlier command output is not captured in this artifact."
        )
    return notes


def _duplicate(entries, entry):
    """Skip an already retained echo of the same client record."""
    for existing in entries[-64:]:
        if (
            existing.get("origin") == entry.get("origin")
            and (existing.get("client") or {}).get("player")
            == (entry.get("client") or {}).get("player")
            and existing.get("digest") == entry.get("digest")
        ):
            return True
    return False


def _observed_sources(scan):
    """Describe what the channel actually observed, without over-claiming."""
    forwarded = int(scan.get("bridge_forwarded") or 0)
    returns = int(scan.get("evaluation_returns") or 0)
    if scan.get("inaccessible"):
        state = "unavailable"
        detail = f"The owned server log was not readable: {scan['inaccessible']}"
    elif forwarded:
        state = "observed"
        detail = (
            "Forwarded client diagnostic blocks were found in the owned server log."
        )
    elif scan.get("scanned_bytes"):
        state = "not_observed"
        detail = (
            "No forwarded client diagnostic was found in the scanned server log. "
            "Absence is not proof that clients produced no output: the in-game "
            "bridge may be disabled and Unreal buffers client-side writes."
        )
    else:
        state = "not_scanned"
        detail = "No server log bytes have been scanned yet."
    return {
        "bridge_forwarded": {"state": state, "records": forwarded, "detail": detail},
        "evaluation_returns": {
            "state": "observed" if returns else "not_observed",
            "records": returns,
            "detail": "ClientLuaResult echoes of client evaluation returns.",
        },
        "native_windows_logs": {
            "state": "not_attributed",
            "detail": "Host client logs are machine-global; read them with logs --target client and never as per-client evidence.",
        },
    }


#: Largest window of already-scanned bytes digested to detect a replacement.
#: The whole window is compared because two different log blocks can open with the
#: same characters, and a replacement can also keep the file's size.
WINDOW_BYTES = 65536


def _set_binary(fd):
    """Put a file descriptor in binary mode.

    On Windows a descriptor opened for raw writes still starts in text mode, so
    ``os.write`` translates every newline and the artifact no longer holds the bytes
    this process received. POSIX has no such mode.
    """
    if os.name != "nt":
        return
    import msvcrt

    msvcrt.setmode(fd, os.O_BINARY)


def _read_window(path, length):
    """Read up to ``length`` bytes from the start of a log, or None if unreadable."""
    if length <= 0:
        return None
    try:
        with path.open("rb") as file:
            return file.read(length)
    except OSError:
        return None


def _window_key(data):
    """Hex digest of a window, so the recorded scan state stays JSON-serializable."""
    return None if data is None else hashlib.sha256(data).hexdigest()


def _scan_source(scan, source):
    """Read new bytes from the owned server log; returns ``(text, scan, rotated)``."""
    if not source:
        scan["inaccessible"] = "no owned server log"
        return "", scan, False
    path = Path(source)
    try:
        stat = path.stat()
    except OSError as error:
        scan["inaccessible"] = str(error)
        return "", scan, False
    rotated = False
    offset = int(scan.get("offset") or 0)
    # A replaced log can reuse the inode and keep the file's size, so the bytes that
    # were already scanned are the reliable tie-breaker: an append leaves every one of
    # them in place, while a replacement rewrites them. Only the overlap is compared,
    # so a replacement that is merely longer is still detected.
    scanned = int(scan.get("scanned_bytes") or 0)
    # The recorded digest covers the previously existing bytes only, so the same
    # window is digested here and compared like for like.
    overlap = min(offset, WINDOW_BYTES)
    window = _read_window(path, overlap)
    owned = _window_key(None if window is None else window[:overlap])
    replaced = bool(scan.get("window") and overlap and owned != scan["window"])
    # The digest recorded after this scan must describe the bytes that will exist
    # then, otherwise the next scan would have nothing to compare against.
    follow = min(offset, WINDOW_BYTES, stat.st_size)
    if (
        scan.get("inode") not in (None, stat.st_ino)
        or stat.st_size < offset
        or replaced
    ):
        rotated = True
        offset = 0
        follow = 0
    if stat.st_size == offset:
        scan.update(
            inode=stat.st_ino,
            scanned_bytes=scanned,
            window=_window_key(_read_window(path, follow)),
            size=stat.st_size,
            offset=offset,
            truncated_scan=False,
        )
        return "", scan, rotated
    if stat.st_size - offset > MAX_SCAN_BYTES:
        # Only the bounded tail is scanned; the skipped prefix is not claimed.
        offset = stat.st_size - MAX_SCAN_BYTES
        scan["truncated_scan"] = True
    try:
        with path.open("rb") as file:
            file.seek(offset)
            data = file.read(MAX_SCAN_BYTES)
    except OSError as error:
        scan["inaccessible"] = str(error)
        return "", scan, rotated
    newline = data.rfind(b"\n")
    if newline < 0:
        # A partial line is left for the next scan rather than parsed early.
        scan.update(
            inode=stat.st_ino,
            scanned_bytes=scanned,
            window=_window_key(_read_window(path, follow)),
            size=stat.st_size,
            offset=offset,
        )
        return "", scan, rotated
    follow = min(offset + newline + 1, WINDOW_BYTES, stat.st_size)
    complete = data[: newline + 1]
    # NUL padding is counted here and removed per attributed record, so a
    # padded record is marked incomplete instead of silently presented.
    scan["nul_removed"] = int(scan.get("nul_removed") or 0) + complete.count(b"\x00")
    text = complete.decode("utf-8", errors="replace")
    scan.update(
        inode=stat.st_ino,
        window=_window_key(_read_window(path, follow)),
        size=stat.st_size,
        offset=offset + newline + 1,
        scanned_bytes=int(scan.get("scanned_bytes") or 0) + len(complete),
    )
    return text, scan, rotated
