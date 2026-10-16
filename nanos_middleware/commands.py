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
    output = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", output)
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
    output = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", output)
    active = set()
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
    for line in re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", output).splitlines():
        if any(
            marker in line
            for marker in ("CONSOLE:", "Executing:", "[echo]", "COMMAND_END ")
        ):
            continue
        if re.search(
            r"(?:^|\s)(?:Usage:|Unknown command:|Command not found:)", line, re.I
        ):
            return line.strip()
    return None
