"""Read-only execution identity and configured server port diagnostics."""

import errno
import os
import socket
import sys
import tomllib
from pathlib import Path


def execution_context():
    context = {"launcher_pid": os.getpid()}
    for name, path in (
        ("pid_namespace", "/proc/self/ns/pid"),
        ("network_namespace", "/proc/self/ns/net"),
        ("boot_id", "/proc/sys/kernel/random/boot_id"),
    ):
        try:
            context[name] = (
                Path(path).read_text().strip()
                if name == "boot_id"
                else os.readlink(path)
            )
        except OSError:
            pass
    return context


def context_matches(owner):
    current = execution_context()
    return all(
        not owner.get(key) or owner[key] == current.get(key)
        for key in ("pid_namespace", "boot_id")
    )


def _extract_network_config(data):
    """Extract port/query_port from Config.toml across schema versions.

    Nanos World 1.173.0+ stores `port` and `query_port` under `[network]`;
    older configurations used `[discover]` or `[server]`. `[network]` wins
    when present so migrated files do not fall back to stale keys.
    """
    if not isinstance(data, dict):
        return {}
    merged = {}
    for section in ("discover", "server", "network"):
        table = data.get(section)
        if isinstance(table, dict):
            merged.update(table)
    return merged


def configured_ports(root, port=None, extra_args=(), custom_settings=None):
    network = {}
    try:
        with (Path(root) / "Config.toml").open("rb") as stream:
            network = _extract_network_config(tomllib.load(stream))
    except (OSError, ValueError):
        pass
    if custom_settings:
        try:
            network.update(_extract_network_config(tomllib.loads(custom_settings)))
        except ValueError:
            pass
    game = port if port is not None else network.get("port", 7777)
    query = network.get("query_port", 7778)
    # Extra CLI arguments follow the explicit --port and take precedence.
    for index, argument in enumerate(extra_args):
        if argument.startswith("--port="):
            game = argument.split("=", 1)[1]
        elif argument == "--port" and index + 1 < len(extra_args):
            game = extra_args[index + 1]
        elif argument.startswith("--query_port="):
            query = argument.split("=", 1)[1]
        elif argument == "--query_port" and index + 1 < len(extra_args):
            query = extra_args[index + 1]
    game, query = int(game), int(query)
    if not 1 <= game <= 65535 or not 1 <= query <= 65535:
        raise ValueError("Server and query ports must be between 1 and 65535")
    return list(dict.fromkeys([("tcp", game), ("udp", game), ("udp", query)]))


def port_conflicts(ports):
    conflicts = []
    for protocol, number in ports:
        with socket.socket(
            socket.AF_INET,
            socket.SOCK_STREAM if protocol == "tcp" else socket.SOCK_DGRAM,
        ) as sock:
            if sys.platform == "win32":
                # Windows permits default wildcard/specific binds to coexist.
                # An exclusive probe detects occupied interfaces for TCP and UDP.
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            elif protocol == "tcp":
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                sock.bind(("0.0.0.0", number))
            except OSError as exc:
                if exc.errno not in (errno.EADDRINUSE, errno.EACCES, 10048, 10013):
                    raise
                conflicts.append(
                    {"protocol": protocol, "port": number, "reason": str(exc)}
                )
    return conflicts


def server_diagnostics(root, record, process):
    """Port evidence never establishes process ownership or permits termination."""
    state = {"alive": "RUNNING", "dead": "STOPPED"}.get(process, "UNKNOWN")
    conflicts = []
    if process != "alive":
        ports = (record or {}).get("ports") or configured_ports(
            root, (record or {}).get("port")
        )
        conflicts = port_conflicts(ports)
        if record and not context_matches(record.get("owner", {})):
            state = "INACCESSIBLE"
        elif conflicts:
            state = "INACCESSIBLE" if record else "UNTRACKED"
    return {"state": state, "port_conflicts": conflicts}


PORT_CONFLICT_MESSAGE = (
    "Configured server ports are unavailable; a server may belong to another "
    "execution context/session. Inspect status through the retained session or "
    "owning host. Port evidence does not verify process ownership."
)
