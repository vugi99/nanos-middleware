"""Correlated middleware diagnostics without shell-style rewriting of Lua source."""

import json
import re
import secrets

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


def diagnostic_request(command):
    if not isinstance(command, str) or not command.strip():
        raise ValueError("Command must be nonempty text")
    parts = command.strip().split(None, 1)
    name = parts[0]
    if name not in DIAGNOSTICS:
        return None
    source = parts[1] if len(parts) == 2 else ""
    args = [source] if source else []
    if name == "client_lua_run" and source:
        target = source.split(None, 1)
        if target[0] == "all" or target[0].isdigit():
            args = [target[0], target[1] if len(target) == 2 else ""]
    if sum(len(value.encode("utf-8")) for value in args) > 8192:
        raise ValueError("Middleware diagnostic arguments exceed 8192 bytes")
    return {"id": secrets.token_hex(16), "command": name, "args": args}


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
