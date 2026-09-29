"""Windows standard-library helper. Reads one bounded JSON request on stdin."""

import ctypes as ct
import json
import os
import struct
import sys
import threading
import zlib
from ctypes import wintypes as wt
from pathlib import Path

MAX_PIXELS = 20_000_000


def descendant_pids(processes, roots):
    """Pure process-tree traversal, also safe for cyclic/incomplete snapshots."""
    names = {p["pid"]: p["name"].lower() for p in processes}
    scope = {p for p in roots if names.get(p) == "nanosworld.exe"}
    while True:
        children = {p["pid"] for p in processes if p["parent"] in scope}
        expanded = scope | children
        if expanded == scope:
            return scope
        scope = expanded


def process_snapshot():
    class ProcessEntry(ct.Structure):
        _fields_ = [("size", wt.DWORD), ("usage", wt.DWORD), ("pid", wt.DWORD),
                    ("heap", ct.c_size_t), ("module", wt.DWORD), ("threads", wt.DWORD),
                    ("parent", wt.DWORD), ("priority", wt.LONG), ("flags", wt.DWORD),
                    ("name", wt.WCHAR * 260)]

    kernel = ct.WinDLL("kernel32", use_last_error=True)
    kernel.CreateToolhelp32Snapshot.argtypes = [wt.DWORD, wt.DWORD]
    kernel.CreateToolhelp32Snapshot.restype = wt.HANDLE
    kernel.Process32FirstW.argtypes = [wt.HANDLE, ct.POINTER(ProcessEntry)]
    kernel.Process32NextW.argtypes = [wt.HANDLE, ct.POINTER(ProcessEntry)]
    kernel.CloseHandle.argtypes = [wt.HANDLE]
    handle = kernel.CreateToolhelp32Snapshot(2, 0)
    if handle == ct.c_void_p(-1).value:
        raise ct.WinError(ct.get_last_error())
    processes = []
    try:
        entry = ProcessEntry()
        entry.size = ct.sizeof(entry)
        if not kernel.Process32FirstW(handle, ct.byref(entry)):
            raise ct.WinError(ct.get_last_error())
        while True:
            processes.append({"pid": entry.pid, "parent": entry.parent, "name": entry.name})
            if not kernel.Process32NextW(handle, ct.byref(entry)):
                break
    finally:
        kernel.CloseHandle(handle)
    return processes


def scoped_windows(roots):
    scope = descendant_pids(process_snapshot(), roots)
    user = ct.WinDLL("user32", use_last_error=True)
    user.IsWindowVisible.argtypes = [wt.HWND]
    user.GetWindowTextW.argtypes = [wt.HWND, wt.LPWSTR, ct.c_int]
    user.GetClassNameW.argtypes = [wt.HWND, wt.LPWSTR, ct.c_int]
    user.GetWindowThreadProcessId.argtypes = [wt.HWND, ct.POINTER(wt.DWORD)]
    user.GetWindowRect.argtypes = [wt.HWND, ct.POINTER(wt.RECT)]
    user.IsIconic.argtypes = [wt.HWND]
    found = []

    @ct.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
    def visit(hwnd, _):
        pid = wt.DWORD()
        user.GetWindowThreadProcessId(hwnd, ct.byref(pid))
        if pid.value not in scope or not user.IsWindowVisible(hwnd):
            return True
        title, name, rect = ct.create_unicode_buffer(4096), ct.create_unicode_buffer(256), wt.RECT()
        user.GetWindowTextW(hwnd, title, len(title))
        user.GetClassNameW(hwnd, name, len(name))
        if not user.GetWindowRect(hwnd, ct.byref(rect)):
            return True
        kind = ("devtools" if title.value.lower().startswith("devtools") else
                "game" if name.value == "UnrealWindow" else "other")
        found.append({"hwnd": hwnd, "pid": pid.value, "title": title.value,
                      "class": name.value, "kind": kind,
                      "rect": [rect.left, rect.top, rect.right, rect.bottom],
                      "minimized": bool(user.IsIconic(hwnd))})
        return True

    user.EnumWindows.argtypes = [ct.c_void_p, wt.LPARAM]
    if not user.EnumWindows(visit, 0):
        raise ct.WinError(ct.get_last_error())
    return found


def select_window(windows, hwnd=None, kind="game"):
    if kind not in ("game", "devtools", "any"):
        raise ValueError("Invalid window kind")
    candidates = [w for w in windows if w["hwnd"] == hwnd] if hwnd is not None else [
        w for w in windows if kind == "any" or w["kind"] == kind]
    if not candidates:
        raise ValueError("No matching tracked client window; light clients have no game render window")
    if len(candidates) != 1:
        raise ValueError("Multiple windows match; select a window handle from the window list")
    if candidates[0]["minimized"]:
        raise ValueError("Window is minimized; restore it before capture")
    return candidates[0]


def encode_png(width, height, bgra):
    if width <= 0 or height <= 0 or width * height > MAX_PIXELS or len(bgra) != width * height * 4:
        raise ValueError("Invalid or excessive screenshot dimensions")
    rows = bytearray()
    for y in range(height):
        rows.append(0)
        row = bgra[y * width * 4:(y + 1) * width * 4]
        rgb = bytearray(width * 3)
        rgb[0::3], rgb[1::3], rgb[2::3] = row[2::4], row[1::4], row[0::4]
        rows.extend(rgb)

    def chunk(kind, data):
        return struct.pack("!I", len(data)) + kind + data + struct.pack("!I", zlib.crc32(kind + data))

    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack("!IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b""))


def screenshot(window, output):
    handle = window["hwnd"]
    user, gdi = ct.WinDLL("user32", use_last_error=True), ct.WinDLL("gdi32", use_last_error=True)
    user.GetWindowRect.argtypes = [wt.HWND, ct.POINTER(wt.RECT)]
    user.GetWindowThreadProcessId.argtypes = [wt.HWND, ct.POINTER(wt.DWORD)]
    user.GetWindowDC.argtypes, user.GetWindowDC.restype = [wt.HWND], wt.HDC
    user.ReleaseDC.argtypes = [wt.HWND, wt.HDC]
    user.PrintWindow.argtypes = [wt.HWND, wt.HDC, wt.UINT]
    gdi.CreateCompatibleDC.argtypes, gdi.CreateCompatibleDC.restype = [wt.HDC], wt.HDC
    gdi.CreateCompatibleBitmap.argtypes = [wt.HDC, ct.c_int, ct.c_int]
    gdi.CreateCompatibleBitmap.restype = wt.HBITMAP
    gdi.SelectObject.argtypes, gdi.SelectObject.restype = [wt.HDC, wt.HGDIOBJ], wt.HGDIOBJ
    gdi.GetDIBits.argtypes = [wt.HDC, wt.HBITMAP, wt.UINT, wt.UINT, ct.c_void_p, ct.c_void_p, wt.UINT]
    gdi.DeleteObject.argtypes, gdi.DeleteDC.argtypes = [wt.HGDIOBJ], [wt.HDC]
    # Recheck ownership immediately before issuing a rendering request.
    pid, rect = wt.DWORD(), wt.RECT()
    user.GetWindowThreadProcessId(handle, ct.byref(pid))
    if pid.value != window["pid"] or not user.GetWindowRect(handle, ct.byref(rect)):
        raise ValueError("Window closed or its handle changed owner")
    width, height = rect.right - rect.left, rect.bottom - rect.top
    if width <= 0 or height <= 0 or width * height > MAX_PIXELS:
        raise ValueError("Window has no bounded drawable dimensions")
    dc = memory = bitmap = previous = None
    selected = False
    try:
        dc = user.GetWindowDC(handle)
        if not dc:
            raise ct.WinError(ct.get_last_error())
        memory = gdi.CreateCompatibleDC(dc)
        bitmap = gdi.CreateCompatibleBitmap(dc, width, height)
        if not memory or not bitmap:
            raise ct.WinError(ct.get_last_error())
        previous = gdi.SelectObject(memory, bitmap)
        if not previous or previous == ct.c_void_p(-1).value:
            raise ct.WinError(ct.get_last_error())
        selected = True
        if not user.PrintWindow(handle, memory, 2):
            raise ct.WinError(ct.get_last_error())
        gdi.SelectObject(memory, previous)
        selected = False
        info = ct.create_string_buffer(struct.pack("<IiiHHIIiiII", 40, width, -height, 1, 32, 0, width * height * 4, 0, 0, 0, 0))
        pixels = ct.create_string_buffer(width * height * 4)
        if gdi.GetDIBits(memory, bitmap, 0, height, pixels, info, 0) != height:
            raise ct.WinError(ct.get_last_error())
        png = encode_png(width, height, pixels.raw)
        # Never expose a partially written PNG.
        temporary = str(output) + f".{os.getpid()}.tmp"
        try:
            Path(temporary).write_bytes(png)
            os.replace(temporary, output)
        finally:
            Path(temporary).unlink(missing_ok=True)
        return {**window, "output": str(output), "width": width, "height": height,
                "mode": "printwindow", "bytes": len(png)}
    finally:
        if selected:
            gdi.SelectObject(memory, previous)
        if bitmap:
            gdi.DeleteObject(bitmap)
        if memory:
            gdi.DeleteDC(memory)
        if dc:
            user.ReleaseDC(handle, dc)


def handle_request(request):
    roots = request.get("roots")
    if not isinstance(roots, list) or not roots or len(roots) > 64 or any(
            isinstance(p, bool) or not isinstance(p, int) or p <= 0 for p in roots):
        raise ValueError("Expected bounded list of client PIDs")
    if request.get("action") not in ("list", "capture"):
        raise ValueError("Unsupported action")
    windows = scoped_windows(roots)
    if request["action"] == "list":
        return windows
    hwnd = request.get("hwnd")
    if hwnd is not None and (isinstance(hwnd, bool) or not isinstance(hwnd, int) or hwnd <= 0):
        raise ValueError("Invalid window handle")
    output = request.get("output")
    if not isinstance(output, str) or not output or Path(output).suffix.lower() != ".png":
        raise ValueError("Expected PNG output path")
    return screenshot(select_window(windows, hwnd, request.get("kind", "game")), output)


def main():
    watchdog = None
    try:
        if sys.platform != "win32":
            raise RuntimeError("This helper requires Windows Python")
        # Use physical screen coordinates on displays with DPI scaling.
        ct.WinDLL("user32").SetProcessDPIAware()
        raw = sys.stdin.read(16385)
        if len(raw) > 16384:
            raise ValueError("Request exceeds 16 KiB")
        request = json.loads(raw)
        if not isinstance(request, dict):
            raise ValueError("Expected a JSON object")
        timeout = request.get("timeout", 13)
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not 0 < timeout <= 120:
            raise ValueError("Invalid host timeout")

        def expire():
            # WSL can kill only its interop wrapper. Exit the Windows process too,
            # including when the target hangs inside the native PrintWindow call.
            print(json.dumps({"ok": False, "error": "Native window operation timed out"}), flush=True)
            os._exit(1)

        watchdog = threading.Timer(timeout, expire)
        watchdog.daemon = True
        watchdog.start()
        result = handle_request(request)
        print(json.dumps({"ok": True, "result": result}, ensure_ascii=True))
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=True))
        return 1
    finally:
        if watchdog:
            watchdog.cancel()
    return 0


if __name__ == "__main__":
    sys.exit(main())
