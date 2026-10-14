# Full client startup investigation — 2026-10-14

## Finding

The Windows UE 5.7.4 full client crashes immediately when launched with
`-nosound`. Removing that flag from the same middleware launch allows client
readiness and a successful client Lua round trip. The working directory,
installation, transport, server and window arguments stayed the same in this
comparison. There is no evidence from this comparison that launching outside
Steam or inheriting the middleware directory caused these crashes.

The isolated offline server used private copies of middleware, collider and a
small shared probe. Both launches used `-playtest`, `+connect`, `-windowed`,
`-ResX=1280`, `-ResY=720` and distinct ownership markers. The first succeeded;
adding `-nosound` produced `CLIENT_CRASHED` before readiness. A second run with
`-nosound` reproduced it and verified the improved native dialog reader.

Recent UE crash contexts confirm an `EXCEPTION_ACCESS_VIOLATION` reading address
`0x0000000000000000`, with `SecondsSinceStart=0`. The original recent reports
also contain `-nosound` and matching stack offsets. Shipping symbols are not
available, so the native function causing the null dereference remains unknown.
This is a verified launch workaround for this installation, not a claim about
every engine version or configuration.

## Middleware changes

- Read foreign dialog controls with bounded `WM_GETTEXT` messages, falling back
  to the previous window text API when a control times out. Limit reads to 32
  controls per window and 8192 characters of returned text.
- Include PID, HWND, title and dialog body in `CLIENT_CRASHED` diagnostics.
  Recognize fatal text in the body and prefer readable dialogs over the generic
  crash reporter process. Keep process tree scoping.
- Remove `-nosound` from CLI help and runtime launch examples and document the
  tested full client workaround.

The live fatal dialog now reports:

```text
CLIENT_CRASHED
Error modal PID 7236 HWND 198830: The UE-NanosWorld Game has crashed and will close (#32770)
OK
Fatal error!
```

This client's dialog does not expose a stack trace. Its local crash context
provides the access violation details. Custom rendered crash reporter content
may likewise expose only the title. Existing status and readiness APIs carry
the diagnostic; startup returning a PID alone does not establish readiness.

## Evidence and verification

- [Launch comparison](full-client-launch-20261014/comparison.json): full client
  without `-nosound` ready, successful client Lua round trip; with `-nosound`
  crashed. Both owned client cleanups succeeded.
- [Fatal dialog reproduction](full-client-launch-20261014/fatal-dialog.json):
  actual fatal body captured in the readiness error; owned client cleanup
  succeeded. Both probe servers were stopped in their retained invocations.
- [Crash context excerpts](full-client-launch-20261014/crashes.json): exception,
  command lines, engine version and stack offsets from recent local UE reports.
- [Live gate](full-client-launch-20261014/live-gate.json): all 12 checks passed,
  including authenticated Windows inspection, installation preflight, server
  IPC, client readiness, server/client shared round trips, middleware suites,
  fresh reload readiness and post-reload round trip. Client and server cleanup
  confirmed dead.
- [Unit suite](full-client-launch-20261014/unit.log): 526 tests, five explicit
  platform/live skips; no failures. Ruff lint, configured formatting checks and
  `git diff --check` passed.

Windows client operations were exercised through the authenticated WSL host
bridge. A native Windows server run was not exercised.
