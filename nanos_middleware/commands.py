"""Correlated middleware diagnostics without shell-style rewriting of Lua source."""

import hashlib
import json
import os
import re
import secrets
from pathlib import Path

from .errors import InputValidationError
from .redaction import redact_secrets

DIAGNOSTICS = frozenset(
    {
        "lua_run",
        "client_lua_run",
        "dump_table",
        "dump_special",
        "list_players",
        "list_entities",
        "server_stats",
        "list_packages",
    }
)

COMMAND_END_MARKER = "COMMAND_END "
COMMAND_END_PATTERN = re.compile(r"^COMMAND_END ([0-9a-fA-F]{32}) $")
WAIT_SEMANTICS = "case-insensitive literal substring, not a regular expression"
WAIT_HINT = (
    "No line after the command checkpoint contained the pattern. Matching is a "
    + WAIT_SEMANTICS
    + ": check field names (for example a missing side=), JSON key order and "
    "submitted-source fragments before extending the timeout."
)

# Transport bounds of one diagnostic request. The argument bound is what the Lua
# bridge accepts (`Middleware.Diagnostics.IsValidCommandRequest`, 8192 bytes over
# all arguments); the encoded bound keeps the hex console line inside the console
# transport. Neither limit may be raised to fit a large inline probe.
DIAGNOSTIC_ARGUMENT_LIMIT = 8192
DIAGNOSTIC_REQUEST_LIMIT = 9000
DIAGNOSTIC_HEX_LIMIT = 2 * DIAGNOSTIC_REQUEST_LIMIT
# Bounded excerpts: enough to recognize the input, never the whole payload.
EXCERPT_CHAR_LIMIT = 160
STAGING_RECIPE = 'lua_run return Package.Require("Server/Probe.lua")'
STAGING_REFERENCE = (
    "Packages/<pkg>/Server/Probe.lua (Client/ or Shared/ for the client scope)"
)
STAGED_PROBE_SCOPES = frozenset({"Client", "Shared"})
STAGED_PROBE_MAX_BYTES = 1024 * 1024
STAGED_PROBE_PATH_LIMIT = 256
_STAGED_PACKAGE_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_UNSAFE_SEGMENT_RE = re.compile(r'["\'\\\x00-\x1f\x7f]')
PROBE_CALLABLE_CODE = "PROBE_RETURNED_CALLABLE"
TRUNCATED_CODE = "LUA_INPUT_TRUNCATED"
SYNTAX_CODE = "LUA_SYNTAX_ERROR"

_ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")

# Console and diagnostic source echoes. A single frame may be nested inside
# relay prefixes (`[clogs-bridge] <timestamp> Scripting [<player>] <timestamp>
# SCRIPT [middleware] ...`), so prefixes are consumed repeatedly before the
# keyword is tested. `Executing local client code:` is the client-side frame
# emitted by the `middleware` package before it evaluates a client chunk.
ECHO_KEYWORDS = (
    "CONSOLE:",
    "Executing local client code:",
    "Executing:",
    "[echo]",
)
SOURCE_ECHO_KEYWORDS = ("Executing local client code:", "Executing:")

_LOG_WORDS = "SCRIPT|INFO|WARNING|WARN|ERROR|FATAL|LOG|S_ERR|S_WARN|Display|Scripting|DEBUG|TRACE"
_ECHO_PREFIX = re.compile(
    r"^(?:\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}"
    r"|\[[^\[\]]{1,64}\]"
    r"|(?:" + _LOG_WORDS + r")\b"
    r"|\s+)"
)
_STAMPED = re.compile(
    r"^(?:\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}"
    r"|\[\d{4}\.\d{2}\.\d{2}-[^\]]+\])"
)
_SOURCE_LINE_LIMIT = 4096
_PREFIX_LIMIT = 24

# The engine parser reports end-of-input as `<eof>`; the line number is the
# submitted source line because `load()` names the evaluated chunk
# (`[string "lua_run"]:1:`). Both are the evidence a compile rejection needs to
# tell "the payload was truncated" from "the Lua is wrong".
_EOF_RE = re.compile(r"<\s*eof\s*>", re.I)
_CHUNK_LOCATION_RE = re.compile(r'\[string "([^"]*)"\]:(\d+):')
_RESULT_RE = re.compile(r"^(?:.*?\[[a-z_]{1,32}\]\s*)?Result:\s*(.+?)\s*$")
_CALLABLE_RE = re.compile(r"^function:\s*(?:0x[0-9a-fA-F]+|builtin\b|<[^<>]{0,64}>)")
_ARTIFACT_RE = re.compile(
    r"""Package\s*\.\s*(?:LoadFile|Require)\s*\(\s*["']([^"']{1,256})["']"""
)


def strip_ansi(text):
    """Remove terminal color sequences from one log slice."""
    return _ANSI.sub("", text)


def completion_frame_pattern(pattern):
    """True when the pattern targets a protocol completion frame at all.

    Completion JSON embeds the echoed command source in its payload, so an
    ordinary marker wait must never inspect a completion frame. Only a pattern
    that starts with `COMMAND_END ` opts in.
    """
    return pattern.startswith(COMMAND_END_MARKER)


def completion_id(pattern):
    """Request id pinned by a `COMMAND_END <32 hex digits> ` pattern.

    Returns None for a generic `COMMAND_END ...` pattern that does not pin one
    request. A pinned id restricts eligibility to that request's own frame, so
    a partial or mistyped id cannot be satisfied by another request's payload.
    """
    match = COMMAND_END_PATTERN.match(pattern)
    return match[1] if match else None


def echo_frame(line):
    """Return the echo keyword when a line is a console/source echo frame.

    Prefixes are consumed repeatedly so relayed client lines
    (`[clogs-bridge] ... Scripting [<player>] ... [middleware] ...`) are
    recognized at any nesting depth. Keywords are tested before each prefix
    segment, because `[echo]` is itself a bracketed token. Returns None for
    ordinary output.
    """
    text = strip_ansi(line)
    for _ in range(_PREFIX_LIMIT):
        for keyword in ECHO_KEYWORDS:
            if text.startswith(keyword):
                return keyword
        match = _ECHO_PREFIX.match(text)
        if not match:
            return None
        text = text[match.end() :]
    return None


def is_stamped(line):
    """True when the line starts a new engine-stamped log record."""
    return bool(_STAMPED.match(strip_ansi(line)))


class EchoFilter(object):
    """Line filter excluding supported echo frames and their captured source.

    A multiline `lua_run`/`client_lua_run` chunk is echoed as one prefixed
    frame followed by unstamped source continuation lines, so exclusion is
    stateful: after a source frame, unstamped lines stay excluded until the next
    stamped engine record (or a bounded source line limit).
    """

    def __init__(self, max_source_lines=_SOURCE_LINE_LIMIT):
        self._limit = max_source_lines
        self._source_open = False
        self._source_lines = 0
        self.excluded = 0

    def rejects(self, line):
        """True when the line is an echo frame or part of an echoed source."""
        if self._source_open:
            if is_stamped(line) or self._source_lines >= self._limit:
                self._source_open = False
            else:
                self._source_lines += 1
                self.excluded += 1
                return True
        frame = echo_frame(line)
        if not frame:
            return False
        self.excluded += 1
        if frame in SOURCE_ECHO_KEYWORDS:
            self._source_open = True
            self._source_lines = 0
        return True


def structured_outcomes(line):
    """Outcome tokens from `outcome=TOKEN` and JSON `"outcome": "TOKEN"` fields.

    JSON fields are order-independent, so a Collider-style marker can be
    validated with `required_outcome` without assuming a payload key order.
    """
    outcomes = re.findall(r"(?:^|\s)outcome=([^\s]+)", line)
    outcomes += re.findall(r'"outcome"\s*:\s*"([^"]*)"', line)
    return outcomes


def closest_lines(output, pattern, limit=5, line_limit=300):
    """Rank lines by shared pattern tokens for bounded timeout diagnostics."""
    tokens = {
        token.lower()
        for token in re.findall(r"[A-Za-z0-9_]+", pattern)
        if len(token) > 1
    }
    if not tokens:
        return []
    ranked = []
    for index, line in enumerate(output.splitlines()):
        clean = strip_ansi(line).strip()
        if not clean:
            continue
        lowered = clean.lower()
        score = sum(1 for token in tokens if token in lowered)
        if score:
            ranked.append((-score, index, clean[:line_limit]))
    ranked.sort()
    return [line for _, _, line in ranked[:limit]]


def redacted_excerpt(text, limit=EXCERPT_CHAR_LIMIT):
    """Bounded excerpt naming both ends of the input with secrets redacted.

    The head identifies the payload, the tail is the part a transport cut
    destroys, and the character budget keeps a rejection message readable.
    Line breaks are escaped so one excerpt never turns a diagnostic into
    multiple log lines.
    """
    redacted = redact_secrets(str(text))
    for control, escaped in (
        ("\r\n", "\\n"),
        ("\n", "\\n"),
        ("\r", "\\r"),
        ("\t", "\\t"),
    ):
        redacted = redacted.replace(control, escaped)
    if len(redacted) <= limit:
        return redacted
    head = max(1, (limit - 5) // 2)
    tail = max(1, limit - 5 - head)
    return redacted[:head] + " ... " + redacted[-tail:]


def source_location(source, byte_offset):
    """1-based line/column of a UTF-8 byte offset inside ``source``."""
    offset = max(0, int(byte_offset))
    prefix = source.encode("utf-8")[:offset].decode("utf-8", errors="ignore")
    return {
        "byte": offset,
        "line": prefix.count("\n") + 1,
        "column": len(prefix) - prefix.rfind("\n"),
    }


def source_line(source, line_number, limit=EXCERPT_CHAR_LIMIT):
    """Bounded, redacted text of one 1-based source line, or None."""
    lines = str(source).splitlines()
    if line_number < 1 or line_number > len(lines):
        return None
    return redacted_excerpt(lines[line_number - 1].strip(), limit)


def staged_artifact(source):
    """Package-relative file a probe loads through ``Package.LoadFile``/``Require``."""
    match = _ARTIFACT_RE.search(str(source or ""))
    return match[1] if match else None


def artifact_reference(path, package=None):
    """Pointer to the staged source file behind a probe expression, or None."""
    if not path:
        return None
    if path.startswith("Packages/"):
        return path
    if package:
        pkg = package.strip("/")
        rel = path.lstrip("/")
        if rel == pkg or rel.startswith(pkg + "/"):
            return "Packages/" + rel
        return "Packages/" + pkg + "/" + rel
    return "Packages/" + path.lstrip("/")


def _argument_cut(args):
    """Source-relative cut position for the argument bound across all arguments."""
    offset = DIAGNOSTIC_ARGUMENT_LIMIT - sum(
        len(value.encode("utf-8")) for value in args[:-1]
    )
    return source_location(args[-1] if args else "", offset)


def argument_limit_error(args):
    """InputValidationError for arguments above the 8192-byte diagnostic bound.

    The message separates a local truncation rejection from an engine failure:
    the request never reached the console, so an engine syntax error such as
    ``unfinished string near <eof>`` cannot belong to it.
    """
    received = sum(len(value.encode("utf-8")) for value in args)
    cut = _argument_cut(args)
    return InputValidationError(
        " ".join(
            (
                "Middleware diagnostic arguments exceed 8192 bytes: received "
                f"{received} bytes across {len(args)} argument(s), limit "
                f"{DIAGNOSTIC_ARGUMENT_LIMIT} UTF-8 bytes.",
                "The request was rejected locally and was never dispatched, so an "
                "engine syntax error such as 'unfinished string near <eof>' cannot "
                "be caused by this call; if a longer script was reduced to fit, it "
                "was cut mid-construct.",
                f"Cut point: line {cut['line']} column {cut['column']} "
                f"(byte {DIAGNOSTIC_ARGUMENT_LIMIT} of {received}).",
                f"Excerpt: {redacted_excerpt(args[-1] if args else '')}",
                "Stage the probe in a package file and run a short scoped loader "
                f"instead: {STAGING_RECIPE} [{STAGING_REFERENCE}].",
            )
        )
    )


def encoded_limit_error(args, encoded_bytes, hex_characters, package=None):
    """InputValidationError for a request above the encoded transport bound.

    JSON escaping (not the source) grows the payload, so the received sizes are
    reported without inventing a source cut position.
    """
    source = args[-1] if args else ""
    artifact = artifact_reference(staged_artifact(source), package)
    tail = (
        "Stage the probe in a package file and run a short scoped loader instead: "
        f"{STAGING_RECIPE} [{STAGING_REFERENCE}]."
    )
    if artifact:
        tail += f" Staged source: {artifact}."
    return InputValidationError(
        " ".join(
            (
                "Encoded middleware diagnostic exceeds 9000 bytes: the JSON request "
                f"encodes to {encoded_bytes} bytes ({hex_characters} hex characters, "
                f"limit {DIAGNOSTIC_HEX_LIMIT} hex characters / "
                f"{DIAGNOSTIC_REQUEST_LIMIT} bytes) while the evaluated source is "
                f"{len(source.encode('utf-8'))} bytes across {len(args)} argument(s).",
                "The request was rejected locally and was never dispatched, so no "
                "engine syntax error belongs to this call.",
                f"Excerpt: {redacted_excerpt(source)}",
                tail,
            )
        )
    )


def compile_diagnostic(
    text, *, source=None, received=None, package=None, limit=DIAGNOSTIC_ARGUMENT_LIMIT
):
    """Structured diagnosis for a Lua parse rejection.

    ``truncated`` is only claimed from evidence: either the parser stopped at
    ``<eof>`` (the received source is incomplete) or the engine echoed fewer
    bytes than were submitted (the payload was cut in transport). A plain syntax
    error keeps its engine line number and becomes a bounded, redacted source
    line instead of a bare parser message.
    """
    error = strip_ansi(str(text)).strip()
    sent = len(source.encode("utf-8")) if source is not None else None
    echo_bytes = received if received is not None else sent
    truncated = bool(_EOF_RE.search(error))
    if sent is not None and echo_bytes is not None and echo_bytes < sent:
        detail = (
            f"the engine received {echo_bytes} bytes but {sent} bytes were "
            "submitted, so the payload was truncated in transport"
        )
        truncated = True
    elif truncated:
        detail = (
            "the Lua parser reached the end of the received source, so the input "
            "is truncated (or an unclosed construct was never terminated)"
        )
    else:
        detail = "the Lua parser rejected the received source"
    parts = [f"Lua rejected the submitted source: {detail}."]
    if echo_bytes is not None:
        sent_text = (
            f" of {sent} submitted" if sent is not None and sent != echo_bytes else ""
        )
        parts.append(f"Received {echo_bytes} bytes{sent_text}, limit {limit}.")
    elif sent is not None:
        parts.append(f"Submitted {sent} bytes, limit {limit}.")
    else:
        parts.append(
            f"Received byte length unavailable; limit {limit} UTF-8 bytes per "
            "diagnostic request."
        )
    location = None
    match = _CHUNK_LOCATION_RE.search(error)
    if match:
        location = {"chunk": match[1], "line": int(match[2])}
        parts.append(f"Source location: line {location['line']} of chunk {match[1]!r}.")
    line_text = source_line(source, location["line"]) if location and source else None
    if line_text:
        parts.append(f"Offending source line: {line_text!r}.")
    if source is not None:
        parts.append(f"Source excerpt: {redacted_excerpt(source)}")
    if truncated:
        parts.append(
            "This is a truncation diagnosis, not a bare syntax error: re-send the "
            "complete source, or stage it in a package file and run a short scoped "
            f"loader: {STAGING_RECIPE}."
        )
    artifact = artifact_reference(staged_artifact(source), package)
    if artifact:
        parts.append(f"Staged source: {artifact}.")
    return {
        "code": TRUNCATED_CODE if truncated else SYNTAX_CODE,
        "truncated": truncated,
        "received_bytes": echo_bytes,
        "submitted_bytes": sent,
        "limit": limit,
        "location": location,
        "source_line": line_text,
        "excerpt": redacted_excerpt(source) if source is not None else None,
        "artifact": artifact,
        "engine_error": error,
        "message": " ".join(parts),
    }


def _echo_remainder(line):
    """``(keyword, text_after_keyword)`` for one echo frame, else ``(None, None)``."""
    text = strip_ansi(line)
    for _ in range(_PREFIX_LIMIT):
        for keyword in ECHO_KEYWORDS:
            if text.startswith(keyword):
                return keyword, text[len(keyword) :]
        match = _ECHO_PREFIX.match(text)
        if not match:
            return None, None
        text = text[match.end() :]
    return None, None


def echoed_source(output, max_lines=_SOURCE_LINE_LIMIT, tag=None):
    """Source the engine echoed for the most recent evaluation, or None.

    The middleware prints one ``Executing:`` frame followed by the unstamped
    continuation lines of a multiline chunk. Reassembly stops at the next
    stamped engine record, or - inside a command report, which carries no
    timestamps - at the next ``[<tag>]`` frame such as ``[lua_run] Result:``.
    The result is the payload the engine actually received: the evidence that
    decides whether a submitted payload arrived intact.
    """
    lines = strip_ansi(str(output or "")).splitlines()
    stop = re.compile(r"^\s*\[" + re.escape(tag) + r"\]") if tag else None
    start = None
    for index, line in enumerate(lines):
        keyword, remainder = _echo_remainder(line)
        if keyword in SOURCE_ECHO_KEYWORDS:
            start = (index, remainder.lstrip())
    if start is None:
        return None
    chunks = [start[1]]
    for line in lines[start[0] + 1 : start[0] + 1 + max_lines]:
        if is_stamped(line) or (stop is not None and stop.match(line)):
            break
        chunks.append(line)
    return "\n".join(chunks)


def returned_callable(output):
    """Result value when an evaluation returned a function, else None.

    ``lua_run`` prints ``[lua_run] Result: <tostring(value)>`` and a client
    reply carries the bare serialized value, so a probe whose value is a
    callable is recognizable in both places.
    """
    text = strip_ansi(str(output or ""))
    for line in text.splitlines():
        match = _RESULT_RE.match(line)
        if match and _CALLABLE_RE.match(match[1]):
            return match[1]
    candidate = text.strip()
    if _CALLABLE_RE.match(candidate):
        return candidate
    return None


def probe_diagnostic(output, *, source=None, package=None):
    """Explicit incompleteness notice when an evaluated probe is a callable.

    ``Package.LoadFile(path)`` only compiles a file and returns its chunk, and a
    file ending in ``return function() ... end`` returns a second callable. Both
    leave the probe body unexecuted, so neither may read as a completed probe.
    """
    callable_text = returned_callable(output)
    if not callable_text:
        return None
    artifact = artifact_reference(staged_artifact(source), package)
    loader = f'Package.LoadFile("{artifact}")' if artifact else "Package.LoadFile(path)"
    return {
        "code": PROBE_CALLABLE_CODE,
        "executed": False,
        "callable": redacted_excerpt(callable_text, 64),
        "artifact": artifact,
        "excerpt": redacted_excerpt(source) if source is not None else None,
        "message": (
            f"The probe evaluated to a callable ({redacted_excerpt(callable_text, 64)}) "
            "instead of a result: Package.LoadFile(path) compiles the file and returns "
            "its chunk, so the chunk was never run. Call the chunk - "
            f"{loader}() - and if the file itself returns a function, call that too "
            f"({loader}()()). The probe body did not execute, so this reply is "
            "incomplete and is not evidence that the probe passed."
        ),
    }


def parse_staged_client_command(command):
    """Validate a staged-probe command header and return its client target.

    Accepts ``client_lua_run``, ``client_lua_run all``, or
    ``client_lua_run <positive-player-id>``. Rejects non-client commands and
    any inline Lua source combined with a staged probe path.
    """
    if not isinstance(command, str) or not command.strip():
        raise InputValidationError("Command must be nonempty text")
    tokens = command.strip().split()
    if tokens[0] != "client_lua_run":
        raise InputValidationError("staged_probe is only supported for client_lua_run")
    if len(tokens) == 1:
        return "all"
    if len(tokens) > 2:
        raise InputValidationError(
            "staged_probe cannot be combined with inline Lua source"
        )
    target = tokens[1]
    if target == "all":
        return "all"
    if target.isdigit() and int(target) >= 1:
        return target
    raise InputValidationError(
        "staged_probe target must be 'all' or a positive player ID "
        "(do not combine staged_probe with inline Lua source)"
    )


def resolve_staged_probe(path, root, *, package=None, max_bytes=STAGED_PROBE_MAX_BYTES):
    """Resolve, validate, and hash a package-staged client Lua probe file.

    Clients execute staged probes via ``Package.LoadFile(<pkg>/<rel>)()`` so
    sources larger than the 8192-byte inline console bound run without
    minification while preserving the bounded correlated transport. Only files
    under ``<root>/Packages/<package>/Client/`` or ``Shared/`` are accepted
    because ``Server/`` files are not downloaded to clients.

    Returns ``(loader_expression, metadata)``. The digest is computed from the
    server-staged file on disk at dispatch time because Nanos client Lua cannot
    open ``.lua`` files through the ``File`` API; callers should reload the
    package after adding or editing a staged probe.
    """
    if not isinstance(path, (str, os.PathLike)):
        raise InputValidationError("Staged probe path must be nonempty text")
    raw_text = os.fspath(path).strip()
    if not raw_text:
        raise InputValidationError("Staged probe path must be nonempty text")
    if "\x00" in raw_text:
        raise InputValidationError("Staged probe path must not contain NUL bytes")
    if package is not None and (
        not isinstance(package, str)
        or not package.strip()
        or len(package.encode("utf-8")) > 256
    ):
        raise InputValidationError(
            "Package selector must be nonempty text of at most 256 bytes"
        )

    packages_root = (Path(root) / "Packages").resolve()
    normalized = raw_text.replace("\\", "/")
    candidate_input = Path(raw_text)
    if candidate_input.is_absolute():
        resolved_input = candidate_input.resolve(strict=False)
        try:
            rel_to_packages = resolved_input.relative_to(packages_root)
        except ValueError as error:
            raise InputValidationError(
                f"Staged client probe must be inside {packages_root}: {raw_text}"
            ) from error
        segments = list(rel_to_packages.parts)
    else:
        while normalized.startswith("./"):
            normalized = normalized[2:]
        if not normalized or normalized.startswith("/"):
            raise InputValidationError(
                f"Staged client probe path is invalid: {raw_text}"
            )
        segments = normalized.split("/")
        if any(seg in ("", ".", "..") for seg in segments):
            raise InputValidationError(
                f"Staged client probe path must not contain empty or traversal segments: {raw_text}"
            )
        if segments[0].lower() == "packages":
            segments = segments[1:]
        if segments and segments[0] in ("Client", "Shared", "Server"):
            if not package:
                raise InputValidationError(
                    "Package-relative staged probe path requires 'package' "
                    "(or pass Packages/<package>/Client/... or Shared/...)"
                )
            segments = [package.strip()] + segments

    if len(segments) < 3:
        raise InputValidationError(
            "Staged client probe path must be Packages/<package>/Client/<file>.lua "
            "or Packages/<package>/Shared/<file>.lua"
        )
    owner_package, scope = segments[0], segments[1]
    rest = segments[2:]
    if not _STAGED_PACKAGE_RE.match(owner_package):
        raise InputValidationError(
            f"Invalid staged probe package name: {owner_package!r}"
        )
    if scope not in STAGED_PROBE_SCOPES:
        if scope == "Server":
            raise InputValidationError(
                "Staged client probes must be under Client/ or Shared/, not Server/ "
                "(Server/ files are not downloaded to clients)"
            )
        raise InputValidationError(
            f"Staged client probe scope must be Client or Shared, got {scope!r}"
        )
    for segment in rest:
        if segment in ("", ".", "..") or _UNSAFE_SEGMENT_RE.search(segment):
            raise InputValidationError(
                f"Staged client probe path contains disallowed characters: {raw_text}"
            )
    if not rest[-1].lower().endswith(".lua"):
        raise InputValidationError(
            f"Staged client probe must be a .lua file: {raw_text}"
        )

    load_path = "/".join([owner_package, scope] + rest)
    if len(load_path.encode("utf-8")) > STAGED_PROBE_PATH_LIMIT:
        raise InputValidationError(
            f"Staged client probe path exceeds {STAGED_PROBE_PATH_LIMIT} bytes: {load_path}"
        )

    package_root = (packages_root / owner_package).resolve()
    disk_path = packages_root.joinpath(owner_package, scope, *rest)
    if not disk_path.exists():
        raise InputValidationError(
            f"Staged client probe not found: Packages/{load_path}"
        )
    if not disk_path.is_file():
        raise InputValidationError(
            f"Staged client probe is not a regular file: Packages/{load_path}"
        )
    resolved_disk = disk_path.resolve()
    try:
        resolved_disk.relative_to(package_root)
    except ValueError as error:
        raise InputValidationError(
            f"Staged client probe escapes package directory: Packages/{load_path}"
        ) from error

    try:
        size = resolved_disk.stat().st_size
    except OSError as error:
        raise InputValidationError(
            f"Unable to read staged client probe Packages/{load_path}: {error}"
        ) from error
    if size > max_bytes:
        raise InputValidationError(
            f"Staged client probe Packages/{load_path} exceeds {max_bytes} bytes "
            f"(received {size} bytes)"
        )
    try:
        raw_bytes = resolved_disk.read_bytes()
    except OSError as error:
        raise InputValidationError(
            f"Unable to read staged client probe Packages/{load_path}: {error}"
        ) from error
    try:
        raw_bytes.decode("utf-8")
    except UnicodeDecodeError as error:
        raise InputValidationError(
            f"Staged client probe Packages/{load_path} is not valid UTF-8: {error}"
        ) from error

    sha256 = hashlib.sha256(raw_bytes).hexdigest()
    loader = f"return Package.LoadFile({json.dumps(load_path)})()"
    metadata = {
        "kind": "staged_file",
        "path": f"Packages/{load_path}",
        "load_path": load_path,
        "package": owner_package,
        "scope": scope,
        "bytes": len(raw_bytes),
        "sha256": sha256,
        "digest": f"sha256:{sha256}",
        "digest_source": "server_staged_file",
        "client_sync": "unverified_without_reload",
    }
    return loader, metadata


def diagnostic_request(command, *, package=None):
    """Build a correlated middleware diagnostic request.

    Diagnostic command arguments are bounded to 8192 UTF-8 bytes total, and
    package selectors must be nonempty text of at most 256 bytes scoped to Lua
    evaluation commands (lua_run or client_lua_run). InputValidationError is
    raised locally before dispatch when arguments exceed these bounds, naming the
    received byte length, the limit, the cut position and a bounded redacted
    excerpt instead of leaving the caller to decode the payload.
    """
    if not isinstance(command, str) or not command.strip():
        raise InputValidationError("Command must be nonempty text")
    parts = command.strip().split(None, 1)
    name = parts[0]
    if package is not None and (
        not isinstance(package, str)
        or not package.strip()
        or len(package.encode("utf-8")) > 256
    ):
        raise InputValidationError(
            "Package selector must be nonempty text of at most 256 bytes"
        )
    if package is not None and name not in ("lua_run", "client_lua_run"):
        raise InputValidationError("Package selector requires a Lua evaluation command")
    if name not in DIAGNOSTICS:
        return None
    source = parts[1] if len(parts) == 2 else ""
    args = [source] if source else []
    if name == "client_lua_run" and source:
        target = source.split(None, 1)
        if target[0] == "all" or target[0].isdigit():
            args = [target[0], target[1] if len(target) == 2 else ""]
    if sum(len(value.encode("utf-8")) for value in args) > DIAGNOSTIC_ARGUMENT_LIMIT:
        raise argument_limit_error(args)
    request = {"id": secrets.token_hex(16), "command": name, "args": args}
    if package is not None:
        request["package"] = package
    return request


def parse_report(output, request):
    output = strip_ansi(output)
    for line in output.splitlines():
        match = re.search(
            r"COMMAND_END " + re.escape(request["id"]) + r" (\{.*\})$", line
        )
        if not match:
            continue
        result = json.loads(match[1])
        if not isinstance(result, dict):
            raise ValueError("Middleware result must be a JSON object")
        if (
            result.get("id") != request["id"]
            or result.get("command") != request["command"]
            or type(result.get("ok")) is not bool
            or result.get("status") != ("completed" if result["ok"] else "failed")
        ):
            raise ValueError("Invalid correlated middleware command result")
        return result
    raise ValueError("Middleware completion signal has no matching result")


def compilation_failure(output):
    """Fresh native parse errors are observed failures, not correlated verdicts."""
    output = strip_ansi(output)
    active = set()
    echoes = EchoFilter()
    for line in output.splitlines():
        begin = re.search(r"COMMAND_BEGIN ([a-f0-9]{32}) ", line)
        end = re.search(r"COMMAND_END ([a-f0-9]{32}) ", line)
        if begin:
            active.add(begin[1])
            continue
        if end:
            active.discard(end[1])
            continue
        if active:
            continue
        if re.search(r"\b(?:PASS|ok)\b", line, re.I):
            continue
        if echoes.rejects(line):
            continue
        if "CONSOLE:" in line or "Executing:" in line or "[echo]" in line:
            continue
        if re.search(
            r"Failed: (?:Syntax Error:|Required Lua file could not compile:)",
            line,
            re.I,
        ):
            return line.strip()
        if re.search(
            r"\b(?:S_ERR|ScriptingError|ERROR|FATAL)\b.*?(?:Syntax Error:|unexpected symbol near|Error loading[^:]*:|Lua Error on loading file|could not compile)",
            line,
            re.I,
        ):
            return line.strip()
    return None


def console_rejection(output):
    """Recognize native console rejection lines without treating echoed Lua as errors."""
    if "PTEST_SESSION_START " in output:
        return None  # Running suites may deliberately exercise invalid console inputs.
    echoes = EchoFilter()
    for line in strip_ansi(output).splitlines():
        if COMMAND_END_MARKER in line or echoes.rejects(line):
            continue
        if any(marker in line for marker in ("CONSOLE:", "Executing:", "[echo]")):
            continue
        if re.search(
            r"(?:^|\s)(?:Usage:|Unknown command:|Command not found:)", line, re.I
        ):
            return line.strip()
    return None
