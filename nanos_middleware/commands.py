"""Correlated middleware diagnostics without shell-style rewriting of Lua source."""

import json
import re
import secrets

from .errors import InputValidationError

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
    r"|\[[^\[\]]{1,64}\]"
    r"|(?:" + _LOG_WORDS + r")\b)"
)
_SOURCE_LINE_LIMIT = 4096
_PREFIX_LIMIT = 24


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


def diagnostic_request(command, *, package=None):
    """Build a correlated middleware diagnostic request.

    Diagnostic command arguments are bounded to 8192 UTF-8 bytes total, and
    package selectors must be nonempty text of at most 256 bytes scoped to Lua
    evaluation commands (lua_run or client_lua_run). InputValidationError is
    raised locally before dispatch when arguments exceed these bounds.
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
    if sum(len(value.encode("utf-8")) for value in args) > 8192:
        raise InputValidationError("Middleware diagnostic arguments exceed 8192 bytes")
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
