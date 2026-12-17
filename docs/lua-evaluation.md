# Lua Evaluation, Diagnostics, and Staging

### Multiline Lua & Script Execution

Execute Lua files or scripts directly via `exec --file` or standard input:

```bash
# Server Lua evaluation from file
python3 nanos-middleware/scripts/runner.py exec --file /tmp/probe.lua

# Targeted client Lua evaluation (e.g. Player ID 1)
python3 nanos-middleware/scripts/runner.py exec --file /tmp/probe.lua client_lua_run 1

# Package execution
python3 nanos-middleware/scripts/runner.py exec --file /tmp/probe.lua package run my-package

# Interactive or piped stdin stream
python3 nanos-middleware/scripts/runner.py exec --lua - < /tmp/probe.lua
```

A multiline request beginning with `lua_run`, `client_lua_run [id]`, or `package run <package>` is treated as one complete Lua script, encoded into a single console line, and loaded in text mode with the execution environment. Separate console commands must be submitted as distinct requests. Files with `.lua` extension are automatically treated as raw Lua source; other file types are treated as console commands unless `--lua` is specified. Inline evaluation arguments are bounded to 8192 UTF-8 bytes (see [Diagnostic request size limits and staging](#diagnostic-request-size-limits-and-staging)); stage larger scripts inside a package source file and load them with `Package.Require`.

See [NAT-AGENTS.md](../NAT-AGENTS.md) for the complete command reference and operational rules.

---

### Lua evaluation and command failures

`eval` accepts raw Lua, including single-line nested quotes, UTF-8 and multiline sources:

```bash
python scripts/runner.py eval 'return "quoted value"'
python scripts/runner.py server eval -f probe.lua
cat probe.lua | python scripts/runner.py eval -
python scripts/runner.py eval --client 'return Client.GetTime()'
python scripts/runner.py client eval --player 7 'return "client"'
```

The CLI transports source bytes in hex-encoded JSON through `middleware_command`.
This avoids console quote parsing entirely; raw `Runtime.execute` retains decimal
escaping for multiline Lua. `eval` and diagnostic `exec` commands require the
middleware package and wait for their exact `COMMAND_END` ID. Compile and runtime
errors return failed reports, print the actual error, and exit nonzero before any
requested success marker or completion file wait. Native commands report dispatch
or observed output, not a correlated verdict; fresh native compilation errors
abort waits, while echoed commands and nested diagnostic negative tests are excluded.

IPC retries reuse the same deduplicated request ID once. Timeout diagnostics use
only post-request console echoes to distinguish delivered/response-lost from
unknown delivery; missing buffered echoes cannot prove non-delivery. The helper
bounds stdin writes and incoming requests so a stalled command cannot block its
resource guard or status inspection. Do not blindly replay unknown delivery.

### Evaluating in a package environment

```bash
python3 scripts/runner.py eval --package collider 'return Package.GetName()'
python3 scripts/runner.py eval -p collider 'return Package.Require("Shared/Sandbox.lua")'
python3 scripts/runner.py client eval --player 7 --package collider 'return Package.GetName()'
```

`--package` / `-p` selects a loaded package on the execution side. Globals and
package-relative loaders use that environment; global assignments update it.
Omission keeps middleware's environment. Missing packages produce a correlated
`PACKAGE_NOT_LOADED` failure, including client replies. The Python equivalent is
`Runtime.execute_report("lua_run return Package.GetName()", package="collider")`.

### Diagnostic request size limits and staging

Middleware diagnostic commands (`lua_run`, `client_lua_run`, `eval`) enforce
strict transport size bounds:
- **Diagnostic argument limit:** The total UTF-8 byte length across evaluated
  command arguments cannot exceed **8192 bytes**. Exceeding this limit raises
  `InputValidationError: Middleware diagnostic arguments exceed 8192 bytes`,
  extended with the received byte count, the cut position and a redacted excerpt
  (see [below](#local-limits-and-truncation-diagnostics)).
- **Encoded request limit:** The hex-encoded JSON request cannot exceed
  **18,000 hex characters (9000 bytes)**. Exceeding this limit raises
  `InputValidationError: Encoded middleware diagnostic exceeds 9000 bytes`,
  extended with the encoded byte length, the hex-character count and the
  submitted source size.

These bounds are deliberate transport contracts to prevent IPC buffer exhaustion
and unbounded console payloads; do not attempt to increase them to fit large
inline scripts.

When a probe or diagnostic script exceeds the 8192-byte limit (such as large inline
source or extensive data structures), stage the probe as a file inside the target
package (e.g. `Packages/<package>/Server/Probe.lua` or
`Packages/<package>/Shared/Probe.lua`) and execute it via a short diagnostic call:

```bash
# Staged probe execution via CLI
python3 nanos-middleware/scripts/runner.py eval --package <package> 'return Package.Require("Server/Probe.lua")'
```

Or via the Python API:

```python
# Staged probe execution via Runtime API
result = runtime.execute_report(
    'lua_run return Package.Require("Server/Probe.lua")',
    package="<package>",
)
```

For **client** probes larger than 8192 bytes, use the first-class staged probe path (`--staged` on `client eval`, `eval --client`/`--player`, or `exec`, or `staged_probe=` on `Runtime.execute_report`). Place the `.lua` file under `Packages/<package>/Client/` or `Packages/<package>/Shared/` (because `Server/` files are not downloaded to clients):

```bash
python3 nanos-middleware/scripts/runner.py client eval --staged Packages/<package>/Client/Probe.lua
python3 nanos-middleware/scripts/runner.py client eval --player 7 --package <package> --staged Client/Probe.lua --json
python3 nanos-middleware/scripts/runner.py exec --staged Packages/<package>/Shared/Probe.lua client_lua_run 7
```

```python
result = runtime.execute_report(
    "client_lua_run 7",
    package="<package>",
    staged_probe="Client/Probe.lua",
)
```

The middleware validates that the path stays inside `Packages/<package>/Client/` or `Shared/` (rejecting traversal, symlinks escaping the package, `Server/` paths, and non-`.lua` files), hashes the server-staged file with SHA-256, and dispatches a short `return Package.LoadFile("<package>/<rel>")()` loader over the existing correlated `client_lua_run` transport. Replies include `staged_source` (`path`, `load_path`, `package`, `scope`, `bytes`, `sha256`, `digest`, `digest_source`, `client_sync`) and preserve the exact same output bounds (`report["truncated"]`, top-level `truncated`, and `incomplete: true` whenever any output is truncated or not provably complete). Because Nanos client Lua cannot read `.lua` bytes via `File`, the digest covers the server-staged file at dispatch time; reload the package after adding or editing a staged probe so connected clients receive the updated file.

This pattern preserves authentication, package scoping, and the bounded transport
contract while allowing larger probe logic to execute reliably. The scope,
chunk-versus-returned-function contract, supported staging paths and the File API
limits are documented under [the probe recipe](client-output.md#return-and-print-recipe-for-loaded-file-chunks).

#### Local limits and truncation diagnostics

Input rejections are diagnosed explicitly before dispatch rather than surfacing as engine syntax errors:

- **Local argument limit overflow:** Names the received byte count, limit (8192 UTF-8 bytes), cut position, and a bounded redacted excerpt, confirming the request was rejected locally and never dispatched.
- **Encoded request limit overflow:** Reports encoded byte length, hex-character count against the 18,000 limit, and submitted source size.

A parse rejection returned by the game runtime carries `report["input_diagnostic"]`
(and the same block at the top level of the result) with the diagnosis, the byte
counts, the parser location and a source pointer:

| Field | Meaning |
| --- | --- |
| `code` | `LUA_INPUT_TRUNCATED` or `LUA_SYNTAX_ERROR` |
| `truncated` | `true` when the parser stopped at `<eof>` or the engine echoed fewer bytes than were submitted |
| `received_bytes` / `submitted_bytes` | Bytes the engine echoed back / bytes this process submitted |
| `limit` | The 8192-byte diagnostic argument bound |
| `location` | `{"chunk": "lua_run", "line": 3}` when the engine named one |
| `source_line` | The bounded, redacted text of that line |
| `excerpt` | Bounded, redacted head and tail of the submitted source |
| `artifact` | `Packages/<pkg>/...` pointer when the probe loads a staged file |
| `message` | One-line actionable sentence, also printed by the CLI as `[input diagnostic] ...` |

`truncated: true` is only claimed from evidence: the engine parser reporting
`<eof>`, or an engine echo shorter than the submitted source. The raw parser text
is preserved in `engine_error` as evidence; the operator-facing `message` never
reduces to it. Excerpts always pass through the same secret redaction as client
launch diagnostics, so a quoted source line cannot leak a credential.

The `_wait` fail-fast compile path (`LUA_COMPILE_ERROR (observed after command)`)
appends the same diagnosis, so a command whose correlated report never arrives is
still diagnosed as truncation with the byte count the engine echoed.
