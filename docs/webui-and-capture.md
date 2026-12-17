# WebUI Inspection and Native Window Capture

The mandatory `middleware` runtime package supplies the WebUI bridge. Wait for `signals wait --client-ready` before requests. Use `exec "players"` to find a player ID and `webui list` to find that player's UI IDs. These are distinct from Windows process IDs and window handles.

```bash
python3 nanos-middleware/scripts/runner.py webui list --player 1
python3 nanos-middleware/scripts/runner.py webui inspect --player 1 --ui 7
python3 nanos-middleware/scripts/runner.py webui eval --player 1 --ui 7 --expression 'document.title'
python3 nanos-middleware/scripts/runner.py webui open-devtools --player 1 --ui 7
python3 nanos-middleware/scripts/runner.py webui close-devtools --player 1 --ui 7

# Use the tracked client PID from client status (Shipping when available); select an HWND from windows list.
python3 nanos-middleware/scripts/runner.py windows list --pid 1234
python3 nanos-middleware/scripts/runner.py windows screenshot --pid 1234 --hwnd 5678 --output /tmp/client.png
# Alternatively select an unambiguous window by kind (game, devtools, or any).
python3 nanos-middleware/scripts/runner.py windows screenshot --pid 1234 --kind game --output /tmp/game.png
# Capture only the rendered client area, without the native window frame.
python3 nanos-middleware/scripts/runner.py windows screenshot --pid 1234 --kind game --no-frame --output /tmp/game_client.png
```

- WebUI requests support bounded JSON results and errors, including Promise expressions for `eval`; use `--timeout` to bound waiting. Keep expressions and results small. Run evaluation only on trusted development servers.
- Light clients run CEF, so DOM inspection and native DevTools windows work without game rendering. They cannot produce a game screenshot, and auto-resizing UI dimensions may be tiny. Use `client start --full` for layout and game-rendering checks. `--client-ready` does not guarantee that every UI has reached its final layout.
- **Screenshots require a `--full` client.** A light client runs with `-nullrhi`, so it never creates a game render window (the class the capture helper looks for, alongside DevTools). `windows screenshot` refuses a tracked light client by PID with `restart the client with 'client start --full'` instead of returning an empty window list. A full client still runs CEF, so its DevTools windows are capturable too.
- Window capture is available for Windows clients, natively or through WSL. It uses Windows Python 3 and the standard library; set `NAT_WINDOWS_PYTHON` to the Windows interpreter path if discovery fails. Capture resolves child processes from the tracked client PID and validates the selected window belongs to that client.
- A screenshot needs an unambiguous window: select an HWND from `windows list` or a unique `--kind game|devtools` match. Inspect the PNG to verify visible content.
- **Frame capture is composited from two passes, because no single one suffices.** `PrintWindow` with `PW_RENDERFULLCONTENT` is the only variant that returns GPU-composited (DirectX) content, but it leaves the title bar and borders blank — measured on a live windowed client, the whole chrome strip comes back as the flat window brush with a black border, so `--no-frame` is not a frame-less picture of a *decorated* window, just a border-less one. Plain `PrintWindow` paints those decorations correctly but returns a blank/white client area for the game. The default capture therefore splices the rendered client area onto the decorated frame, so the PNG is the full window (`window size = client size + frame`) with both the rendered game and the frame visible. Known cosmetic artifact: the title-bar strip is composited from a separate pass, so it can occasionally show a stale or overlapping window there; the client area is always the requested window's content.
- A minimized window is refused (`restore it before capture`), and a window whose handle changed owner between `windows list` and the capture is rejected rather than captured.
- Verified on a windowed full client (`-windowed -ResX=1280 -ResY=720`, 1296×759 PNG = 1280×720 client + frame) and on the borderless fullscreen window a plain `client start --full` produces (1920×1080). A borderless window has no chrome at all, so there the composite is a no-op — pass `-windowed` via `--extra-args` when the frame itself matters. Exclusive-fullscreen rendering has not been verified.
- Native DevTools opening and screenshots do not imply remote CDP support. No remote CDP endpoint has been verified for the tested client flags.

---
