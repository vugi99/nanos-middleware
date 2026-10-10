"""Console source encoding shared by standalone and managed runtimes."""

import re

# Only execution headers need recognition; console commands are registered dynamically.
LUA_COMMAND_HEADER = re.compile(
    r"\A[ \t]*(lua_run|client_lua_run(?:[ \t]+\d+)?|package[ \t]+run[ \t]+[^\s]+)"
    r"(?=[ \t\r\n]|\Z)[ \t]*(?:\r\n|\r|\n)?"
)


def format_console_command(command: str) -> str:
    """Encode a multiline Lua request as one console line, preserving its source.

    A Lua header owns the entire remaining request. Ordinary console batches
    stay line-oriented; send Lua scripts and other commands in separate requests.
    """
    if "\n" not in command and "\r" not in command:
        return command.strip()
    match = LUA_COMMAND_HEADER.match(command)
    if not match:
        return command.strip()
    source = command[match.end() :]
    # Lua decimal escapes are byte-based and at most three digits. Fixed width
    # preserves UTF-8, all literal delimiters, and physical line endings verbatim.
    encoded = "".join(f"\\{byte:03d}" for byte in source.encode("utf-8"))
    return (
        f'{match.group(1)} return assert(load("{encoded}", "=middleware", "t", _ENV))()'
    )
