"""Windows process identities for client attribution; no process-name kills."""

import base64
import ctypes
import json
import subprocess
import sys

import runtime
import windows_host


def exited(pid):
    """CIM can retain a terminated process while another monitor holds a handle."""
    if sys.platform != 'win32':
        return False
    from ctypes import wintypes
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel.OpenProcess(0x00100000, False, pid)
    if not handle:
        return False
    try:
        return kernel.WaitForSingleObject(handle, 0) == 0
    finally:
        kernel.CloseHandle(handle)


def snapshot():
    """Return PID -> identity, or None when Windows host inspection failed."""
    if windows_host.available():
        try:
            return {int(row['pid']): row for row in windows_host.request('snapshot')}
        except (windows_host.HostError, ValueError, KeyError, TypeError):
            return None
    script = """$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$items = @(Get-CimInstance Win32_Process -Filter "Name = 'NanosWorld.exe' OR Name = 'NanosWorld-Win64-Shipping.exe'" |
    ForEach-Object { @{pid=[int]$_.ProcessId; executable=$_.ExecutablePath;
        created=$_.CreationDate.ToUniversalTime().ToString('o'); command=$_.CommandLine} })
ConvertTo-Json -InputObject $items -Compress
"""
    encoded = base64.b64encode(script.encode('utf-16-le')).decode('ascii')
    command = 'powershell' if sys.platform == 'win32' else 'powershell.exe'
    try:
        result = subprocess.run([command, '-NoProfile', '-NonInteractive', '-EncodedCommand', encoded],
                                capture_output=True, encoding='utf-8', errors='replace', timeout=5,
                                **runtime.hidden_process_options())
        if result.returncode != 0:
            return None
        rows = json.loads(result.stdout.lstrip('\ufeff'))
        if not isinstance(rows, list):
            return None
        return {int(row['pid']): row for row in rows
                if (row.get('executable') and row.get('command')) or not exited(int(row['pid']))}
    except (OSError, subprocess.TimeoutExpired, ValueError, KeyError, TypeError):
        return None


def game_candidates(processes, marker, excluded=()):
    """Only the tagged Shipping game owns the connection; launchers are wrappers."""
    if not marker or not processes:
        return []
    return [identity for pid, identity in processes.items() if pid not in excluded and
            marker in (identity.get('command') or '') and identity.get('created') and
            (identity.get('executable') or '').replace('\\', '/').rsplit('/', 1)[-1].casefold()
            == 'nanosworld-win64-shipping.exe']


def matches(entry, processes):
    """None means inaccessible/unverifiable; False means exited or PID reused."""
    if processes is None or not entry.get('identity'):
        return None
    current = processes.get(entry.get('pid'))
    if current is None:
        return False
    identity = entry['identity']
    if not current.get('created') or not current.get('executable') or not current.get('command'):
        return None
    return (current['created'] == identity.get('created') and
            current['executable'].casefold() == identity.get('executable', '').casefold() and
            entry.get('launch_marker', '') in current['command'] and
            bool(entry.get('launch_marker')))
