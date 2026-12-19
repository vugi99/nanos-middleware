"""Workspace discovery and socket ownership without optional OS utilities."""

import errno
import json
import os
import socket
import sys
from pathlib import Path


def hidden_process_options():
    """Native console helpers must not flash windows during polling/cleanup."""
    return {'creationflags': 0x08000000} if os.name == 'nt' else {}


def workspace(explicit=None):
    if explicit:
        root = Path(explicit).expanduser().resolve()
        if not root.is_dir():
            raise ValueError(f"Workspace does not exist: {root}")
        return root
    current = Path.cwd()
    for root in (current, *current.parents):
        if any((root / name).exists() for name in ('NanosWorldServer', 'NanosWorldServer.sh', 'NanosWorldServer.exe')):
            return root
    return Path(__file__).resolve().parents[2]


def read_state():
    try:
        with open('.logs/server_state.json', encoding='utf-8') as stream:
            state = json.load(stream)
            return state if isinstance(state, dict) else {}
    except (OSError, ValueError):
        return {}


def identity(pid):
    """Linux start ticks distinguish a live server from a reused PID."""
    try:
        stat = Path(f'/proc/{pid}/stat').read_text()
        return stat.rsplit(')', 1)[1].split()[19]
    except (OSError, IndexError):
        return None


def owner_context():
    context = {'launcher_pid': os.getpid(), 'workspace': str(Path.cwd())}
    for name, path in [('pid_namespace', '/proc/self/ns/pid'), ('boot_id', '/proc/sys/kernel/random/boot_id')]:
        try:
            context[name] = os.readlink(path) if name == 'pid_namespace' else Path(path).read_text().strip()
        except OSError:
            pass
    return context


def configured_ports(port=None, extra_args=()):
    network = {}
    try:
        import tomllib
        with open('Config.toml', 'rb') as stream:
            data = tomllib.load(stream)
        table = data.get('network')
        if isinstance(table, dict):
            network = table
    except (OSError, ValueError, ImportError):
        pass
    if isinstance(extra_args, str):
        import shlex
        extra_args = shlex.split(extra_args)
    game = port if port is not None else network.get('port', 7777)
    query = network.get('query_port', 7778)
    for index, argument in enumerate(extra_args):
        if argument.startswith('--port='):
            game = argument.split('=', 1)[1]
        elif argument == '--port' and index + 1 < len(extra_args):
            game = extra_args[index + 1]
        elif argument.startswith('--query_port='):
            query = argument.split('=', 1)[1]
        elif argument == '--query_port' and index + 1 < len(extra_args):
            query = extra_args[index + 1]
    game, query = int(game), int(query)
    if not 1 <= game <= 65535 or not 1 <= query <= 65535:
        raise ValueError('Server and query ports must be between 1 and 65535')
    return list(dict.fromkeys([('tcp', game), ('udp', game), ('udp', query)]))


def socket_owners(ports):
    """Find visible socket inodes/PIDs in this namespace; never guess ownership."""
    inodes = {}
    for protocol in ('tcp', 'udp'):
        for suffix in ('', '6'):
            try:
                lines = Path(f'/proc/net/{protocol}{suffix}').read_text().splitlines()[1:]
            except OSError:
                continue
            for line in lines:
                columns = line.split()
                if len(columns) < 10 or (protocol == 'tcp' and columns[3] != '0A'):
                    continue
                port = int(columns[1].rsplit(':', 1)[1], 16)
                if (protocol, port) in ports:
                    inodes.setdefault(columns[9], set()).add((protocol, port))
    owners = {key: set() for key in ports}
    if not inodes:
        return owners
    for process in Path('/proc').glob('[0-9]*'):
        try:
            descriptors = list((process / 'fd').iterdir())
        except OSError:
            continue
        for descriptor in descriptors:
            try:
                target = os.readlink(descriptor)
            except OSError:
                continue
            inode = target[8:-1] if target.startswith('socket:[') else None
            for key in inodes.get(inode, ()):
                owners[key].add(int(process.name))
    return owners


def port_conflicts(port=None, extra_args=()):
    ports = configured_ports(port, extra_args)
    owners = socket_owners(ports) if sys.platform != 'win32' else {}
    conflicts = []
    for protocol, number in dict.fromkeys(ports):
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM if protocol == 'tcp' else socket.SOCK_DGRAM)
        try:
            if protocol == 'tcp' and sys.platform != 'win32':
                # Ignore TIME_WAIT; an active listener still refuses this bind.
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(('0.0.0.0', number))
        except OSError as exc:
            if exc.errno in (errno.EADDRINUSE, errno.EACCES, 10048, 10013):
                conflicts.append({'protocol': protocol, 'port': number,
                                  'pids': sorted(owners.get((protocol, number), ())), 'reason': str(exc)})
            else:
                raise
        finally:
            sock.close()
    return conflicts


def unavailable_message(conflicts=None):
    state = read_state()
    conflicts = port_conflicts(state.get('port'), state.get('extra_args', ())) if conflicts is None else conflicts
    location = str(Path('.logs').resolve())
    if conflicts:
        label = 'INACCESSIBLE' if state else 'UNTRACKED'
        return f"{label}: configured ports unavailable: {json.dumps(conflicts)}; instance={state.get('instance_id', 'unknown')}, owner={state.get('owner', {})}, state={location}. Run from the owning host/PID namespace; inspect server status, then use server stop --force --pid PID for a verified server."
    if state:
        return f"INACCESSIBLE or stale tracked instance={state.get('instance_id', 'legacy')} owner={state.get('owner', {})}, state={location}; process is not visible here. State preserved. Use the owning host/PID namespace to check it."
    return f"STOPPED: No visible server or occupied configured ports. Workspace={Path.cwd()}, state={location}."
