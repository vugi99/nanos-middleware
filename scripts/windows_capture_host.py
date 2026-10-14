"""Windows standard-library helper. Reads one bounded JSON request on stdin."""

import ctypes as ct
import json
import os
import struct
import sys
import threading
import time
import zlib
from ctypes import wintypes as wt
from pathlib import Path

from windows_host import atomic

MAX_PIXELS = 20_000_000

# Class names an Unreal Engine game window has been observed to use. UE renames
# the window class to the executable name, so a real client reports
# "NanosWorld-Win64-Shipping" (verified live 2026-10-03, UE 5.7.4) while older
# builds and the standalone/UEEditor variants report "UnrealWindow".
GAME_WINDOW_CLASSES = ("unrealwindow", "nanosworld-win64-shipping", "nanosworld")

# Process names that may carry the tracked client's windows. The Steam launcher
# (NanosWorld.exe) does not own the render window: it spawns the shipping
# executable, which owns it. Scope traversal has to accept both, or every
# capture comes back empty.
CLIENT_PROCESS_NAMES = ("nanosworld.exe", "nanosworld-win64-shipping.exe")


def descendant_pids(processes, roots):
    """Pure process-tree traversal, also safe for cyclic/incomplete snapshots."""
    names = {p["pid"]: p["name"].lower() for p in processes}
    scope = {p for p in roots if names.get(p) in CLIENT_PROCESS_NAMES}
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
    user.SendMessageTimeoutW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM,
                                       wt.UINT, wt.UINT, ct.POINTER(ct.c_size_t)]
    user.SendMessageTimeoutW.restype = wt.LPARAM
    found = []

    def dialog_text(hwnd):
        texts = []
        visited = 0

        @ct.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
        def read_child(child, _):
            nonlocal visited
            if visited >= 32:
                return False
            visited += 1
            text = ct.create_unicode_buffer(8192)
            result = ct.c_size_t()
            # GetWindowText cannot read another process's edit controls.
            # WM_GETTEXT is marshalled by Windows; bound each send so a hung
            # crash dialog cannot hang the monitor itself.
            if not user.SendMessageTimeoutW(child, 0x000D, len(text), ct.addressof(text),
                                            0x0002, 50, ct.byref(result)):
                user.GetWindowTextW(child, text, len(text))
            if text.value:
                texts.append(text.value)
            return True

        user.EnumChildWindows.argtypes = [wt.HWND, ct.c_void_p, wt.LPARAM]
        user.EnumChildWindows(hwnd, read_child, 0)
        return "\n".join(texts)[:8192]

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
                "game" if name.value.lower() in GAME_WINDOW_CLASSES else "other")
        found.append({"hwnd": hwnd, "pid": pid.value, "title": title.value,
                      "class": name.value, "kind": kind,
                      "text": dialog_text(hwnd) if kind == "other" else "",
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


def copy_client_area(frame, content, width, height, left, top, right, bottom):
    """Splice the client-area pixels of `content` into the `frame` capture.

    PrintWindow renders only one half of the window depending on the flag: the
    plain call paints the native frame but leaves GPU-composited surfaces blank,
    while PW_RENDERFULLCONTENT paints the rendered game content but leaves the
    frame blank. `frame` supplies the title bar and borders, `content` (taken
    with PW_RENDERFULLCONTENT) supplies the client area.

    Both buffers are top-down 32bpp BGRA rows of `width` pixels. Returns the
    number of rows actually spliced; the caller treats zero as a failure.
    """
    if len(frame) != width * height * 4 or len(content) != len(frame):
        raise ValueError("Frame and content buffers must match the window size")
    left, top = max(0, left), max(0, top)
    right, bottom = min(width, right), min(height, bottom)
    if right <= left or bottom <= top:
        return 0
    span = (right - left) * 4
    for y in range(top, bottom):
        start = (y * width + left) * 4
        frame[start:start + span] = content[start:start + span]
    return bottom - top


def capture_window_bits(handle, width, height, flags):
    """PrintWindow one window into a top-down 32bpp BGRA buffer.

    flags must be a PW_* value: 2 (PW_RENDERFULLCONTENT) is the only variant
    that yields GPU-composited content, while 0 paints the native frame.
    """
    user, gdi = ct.WinDLL("user32", use_last_error=True), ct.WinDLL("gdi32", use_last_error=True)
    user.GetWindowRect.argtypes = [wt.HWND, ct.POINTER(wt.RECT)]
    user.GetWindowDC.argtypes, user.GetWindowDC.restype = [wt.HWND], wt.HDC
    user.ReleaseDC.argtypes = [wt.HWND, wt.HDC]
    user.PrintWindow.argtypes = [wt.HWND, wt.HDC, wt.UINT]
    gdi.CreateCompatibleDC.argtypes, gdi.CreateCompatibleDC.restype = [wt.HDC], wt.HDC
    gdi.CreateCompatibleBitmap.argtypes = [wt.HDC, ct.c_int, ct.c_int]
    gdi.CreateCompatibleBitmap.restype = wt.HBITMAP
    gdi.SelectObject.argtypes, gdi.SelectObject.restype = [wt.HDC, wt.HGDIOBJ], wt.HGDIOBJ
    gdi.GetDIBits.argtypes = [wt.HDC, wt.HBITMAP, wt.UINT, wt.UINT, ct.c_void_p, ct.c_void_p, wt.UINT]
    gdi.DeleteObject.argtypes, gdi.DeleteDC.argtypes = [wt.HGDIOBJ], [wt.HDC]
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
        if not user.PrintWindow(handle, memory, flags):
            raise ct.WinError(ct.get_last_error())
        gdi.SelectObject(memory, previous)
        selected = False
        info = ct.create_string_buffer(struct.pack("<IiiHHIIiiII", 40, width, -height, 1, 32, 0,
                                                   width * height * 4, 0, 0, 0, 0))
        pixels = ct.create_string_buffer(width * height * 4)
        if gdi.GetDIBits(memory, bitmap, 0, height, pixels, info, 0) != height:
            raise ct.WinError(ct.get_last_error())
        return pixels.raw
    finally:
        if selected:
            gdi.SelectObject(memory, previous)
        if bitmap:
            gdi.DeleteObject(bitmap)
        if memory:
            gdi.DeleteDC(memory)
        if dc:
            user.ReleaseDC(handle, dc)


def screenshot(window, output, frame=True):
    """Capture one window, optionally with its native title bar and borders.

    The frame needs two passes: PrintWindow(0) paints the decorations but
    leaves the GPU-composited client area blank, while
    PrintWindow(PW_RENDERFULLCONTENT) paints the rendered content but leaves
    the decorations blank. The second pass's client area is spliced into the
    first. With frame=False the single content pass is used as-is.
    """
    handle = window["hwnd"]
    user = ct.WinDLL("user32", use_last_error=True)
    try:
        user.ShowWindow(handle, 9)
        user.SwitchToThisWindow(handle, True)
    except Exception:
        pass
    user.SetForegroundWindow(handle)
    time.sleep(0.25)
    user.GetWindowRect.argtypes = [wt.HWND, ct.POINTER(wt.RECT)]
    user.GetClientRect.argtypes = [wt.HWND, ct.POINTER(wt.RECT)]
    user.ClientToScreen.argtypes = [wt.HWND, ct.POINTER(wt.POINT)]
    user.GetWindowThreadProcessId.argtypes = [wt.HWND, ct.POINTER(wt.DWORD)]
    # Recheck ownership immediately before issuing a rendering request.
    pid, rect = wt.DWORD(), wt.RECT()
    user.GetWindowThreadProcessId(handle, ct.byref(pid))
    if pid.value != window["pid"] or not user.GetWindowRect(handle, ct.byref(rect)):
        raise ValueError("Window closed or its handle changed owner")
    width, height = rect.right - rect.left, rect.bottom - rect.top
    if width <= 0 or height <= 0 or width * height > MAX_PIXELS:
        raise ValueError("Window has no bounded drawable dimensions")
    content = capture_window_bits(handle, width, height, 2)
    mode = "printwindow-fullcontent"
    if frame:
        client, origin = wt.RECT(), wt.POINT()
        if not user.GetClientRect(handle, ct.byref(client)) or \
                not user.ClientToScreen(handle, ct.byref(origin)):
            raise ValueError("Window client area is unavailable")
        left, top = origin.x - rect.left, origin.y - rect.top
        decorated = bytearray(capture_window_bits(handle, width, height, 0))
        if not copy_client_area(decorated, content, width, height, left, top,
                                left + client.right, top + client.bottom):
            raise ValueError("Window client area is empty")
        content, mode = bytes(decorated), "printwindow-frame+fullcontent"
    png = encode_png(width, height, content)
    # Never expose a partially written PNG.
    temporary = str(output) + f".{os.getpid()}.tmp"
    try:
        Path(temporary).write_bytes(png)
        os.replace(temporary, output)
    finally:
        Path(temporary).unlink(missing_ok=True)
    return {**window, "output": str(output), "width": width, "height": height,
            "mode": mode, "bytes": len(png)}


def handle_request(request):
    roots = request.get("roots")
    if not isinstance(roots, list) or not roots or len(roots) > 64 or any(
            isinstance(p, bool) or not isinstance(p, int) or p <= 0 for p in roots):
        raise ValueError("Expected bounded list of client PIDs")
    if request.get("action") not in ("list", "capture"):
        raise ValueError("Unsupported action")
    if request.get('identities') is not None:
        import client_processes
        entries = request['identities']
        snapshot = client_processes.snapshot()
        if not isinstance(entries, list) or any(not any(
            isinstance(entry, dict) and entry.get('pid') == pid and
            client_processes.matches(entry, snapshot) is True for entry in entries
        ) for pid in roots):
            raise ValueError('Client process identity changed or unavailable; capture refused')
    windows = scoped_windows(roots)
    if request["action"] == "list":
        return windows
    hwnd = request.get("hwnd")
    if hwnd is not None and (isinstance(hwnd, bool) or not isinstance(hwnd, int) or hwnd <= 0):
        raise ValueError("Invalid window handle")
    frame = request.get("frame", True)
    if not isinstance(frame, bool):
        raise ValueError("Invalid frame selection")
    output = request.get("output")
    if not isinstance(output, str) or not output or Path(output).suffix.lower() != ".png":
        raise ValueError("Expected PNG output path")
    return screenshot(select_window(windows, hwnd, request.get("kind", "game")), output, frame)


def steam_diagnostic(processes, windows, roots):
    """Identify Steam-required launch dialogs only in the tracked client tree."""
    scope = descendant_pids(processes, roots)
    for window in windows:
        if window["pid"] not in scope:
            continue
        message = window.get("title", "") + "\n" + window.get("text", "")
        lowered = message.casefold()
        if "steam" in lowered and any(phrase in lowered for phrase in (
            "please launch", "please start", "not running", "must be running",
            "unable to initialize steam", "failed to initialize steam", "steam must",
        )):
            return f"Steam-required dialog HWND {window['hwnd']}: {message.strip()}. Start Steam on the client host and retry."
    return None


def crash_diagnostic(processes, windows, roots):
    """Classify only windows/processes inside the tracked client's tree."""
    scope = descendant_pids(processes, roots)
    for window in windows:
        message = window.get("title", "") + "\n" + window.get("text", "")
        if window["pid"] in scope and (window["class"] == "#32770" or
                any(word in message.casefold() for word in ("fatal error", "crash", "unhandled exception"))):
            # Prefer the dialog over the reporter process: the body contains
            # the UE assertion, exception and stack that agents need to diagnose.
            return (f"Error modal PID {window['pid']} HWND {window['hwnd']}: "
                    f"{window['title']} ({window['class']})\n{window.get('text', '')}")[:8192]
    for process in processes:
        if process["pid"] in scope and process["name"].lower().startswith("crashreportclient"):
            return f"Crash reporter PID {process['pid']} ({process['name']})"
    return None


def disable_quick_edit(kernel, pid):
    """Attach to the client's console; change only that console's input mode."""
    kernel.FreeConsole()
    if not kernel.AttachConsole(pid):
        return False
    handle = None
    try:
        # CONIN$ works even though the monitor's stdin is redirected to NUL.
        handle = kernel.CreateFileW("CONIN$", 0xC0000000, 3, None, 3, 0, None)
        if handle == ct.c_void_p(-1).value:
            return False
        mode = wt.DWORD()
        if not kernel.GetConsoleMode(handle, ct.byref(mode)):
            return False
        # ENABLE_EXTENDED_FLAGS must be set for clearing QUICK_EDIT to apply.
        return bool(kernel.SetConsoleMode(handle, (mode.value | 0x80) & ~0x40))
    finally:
        if handle and handle != ct.c_void_p(-1).value:
            kernel.CloseHandle(handle)
        kernel.FreeConsole()


def monitor_client(pid, spawn_time, output):
    """Poll native health every 0.5s, retaining handles for launcher and game."""
    kernel = ct.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
    kernel.OpenProcess.restype = wt.HANDLE
    kernel.CloseHandle.argtypes = [wt.HANDLE]
    kernel.GetExitCodeProcess.argtypes = [wt.HANDLE, ct.POINTER(wt.DWORD)]
    kernel.WaitForSingleObject.argtypes = [wt.HANDLE, wt.DWORD]
    kernel.AttachConsole.argtypes = [wt.DWORD]
    kernel.CreateFileW.argtypes = [wt.LPCWSTR, wt.DWORD, wt.DWORD, ct.c_void_p, wt.DWORD, wt.DWORD, wt.HANDLE]
    kernel.CreateFileW.restype = wt.HANDLE
    kernel.GetConsoleMode.argtypes = [wt.HANDLE, ct.POINTER(wt.DWORD)]
    kernel.SetConsoleMode.argtypes = [wt.HANDLE, wt.DWORD]
    handles = {}
    protected = set()
    output = Path(output)
    try:
        while True:
            processes = process_snapshot()
            scope = descendant_pids(processes, [pid])
            # Retain known descendants when a launcher disappears.
            scope |= descendant_pids(processes, list(handles))
            for process in processes:
                child = process["pid"]
                if child in scope and process["name"].lower() in CLIENT_PROCESS_NAMES:
                    if child not in handles:
                        handle = kernel.OpenProcess(0x100000 | 0x1000, False, child)
                        if handle:
                            handles[child] = handle
                    if disable_quick_edit(kernel, child):
                        protected.add(child)
            state = {"pid": pid, "spawn_time": spawn_time, "checked_at": time.time(),
                     "quick_edit_disabled_pids": sorted(protected)}
            for child, handle in handles.items():
                if kernel.WaitForSingleObject(handle, 0) == 0:
                    # A launcher may exit normally after handing off to its
                    # shipping process; keep supervising that live descendant.
                    if child == pid and any(other != pid and kernel.WaitForSingleObject(other_handle, 0) == 258
                                            for other, other_handle in handles.items()):
                        continue
                    code = wt.DWORD()
                    exit_code = f"0x{code.value:08X}" if kernel.GetExitCodeProcess(handle, ct.byref(code)) else "unavailable"
                    state.update(code="CLIENT_EXITED", process_pid=child, exit_code=exit_code,
                                 detail=f"Process {child} terminated with exit code {exit_code}")
                    break
            if not state.get("code"):
                windows = scoped_windows(list(scope) or [pid])
                roots = list(handles) or [pid]
                steam_error = steam_diagnostic(processes, windows, roots)
                detail = crash_diagnostic(processes, windows, roots)
                if steam_error:
                    state.update(code="STEAM_NOT_RUNNING", detail=steam_error)
                elif detail:
                    state.update(code="CLIENT_CRASHED", detail=detail)
                elif not scope:
                    state.update(code="CLIENT_EXITED", detail="Process exited before monitor attached; exit code unavailable")
            try:
                atomic(output, state)
            except OSError as error:
                print(f"Client health publication failed: {error}", flush=True)
            if state.get("code") in ("CLIENT_EXITED", "STEAM_NOT_RUNNING"):
                break
            time.sleep(0.5)
    finally:
        for handle in handles.values():
            kernel.CloseHandle(handle)


def main():
    if len(sys.argv) == 5 and sys.argv[1] == "--monitor":
        monitor_client(int(sys.argv[2]), float(sys.argv[3]), sys.argv[4])
        return 0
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
