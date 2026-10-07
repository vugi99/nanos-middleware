"""Windows process identities for client attribution; no process-name kills."""

import base64
import json
import subprocess
import sys


def snapshot():
    """Return PID -> identity, or None when Windows host inspection failed."""
    script = """$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$items = @(Get-CimInstance Win32_Process -Filter "Name = 'NanosWorld.exe'" |
    ForEach-Object { @{pid=[int]$_.ProcessId; executable=$_.ExecutablePath;
        created=$_.CreationDate.ToUniversalTime().ToString('o'); command=$_.CommandLine} })
ConvertTo-Json -InputObject $items -Compress
"""
    encoded = base64.b64encode(script.encode('utf-16-le')).decode('ascii')
    command = 'powershell' if sys.platform == 'win32' else 'powershell.exe'
    try:
        result = subprocess.run([command, '-NoProfile', '-NonInteractive', '-EncodedCommand', encoded],
                                capture_output=True, encoding='utf-8', errors='replace', timeout=5)
        if result.returncode != 0:
            return None
        rows = json.loads(result.stdout.lstrip('\ufeff'))
        if not isinstance(rows, list):
            return None
        return {int(row['pid']): row for row in rows}
    except (OSError, subprocess.TimeoutExpired, ValueError, KeyError, TypeError):
        return None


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
