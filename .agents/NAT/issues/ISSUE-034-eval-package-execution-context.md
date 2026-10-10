# Support --package execution context in runner.py eval via registry environment lookup

- **GitHub Issue**: [#34](https://github.com/vugi99/nanos-middleware/issues/34)
- **Status**: Open
- **GitHub State**: OPEN
- **Category**: Feature Request
- **Created At**: 2026-10-10T17:02:22Z
- **Updated At**: 2026-10-10

## Original Report

## Problem Description

`runner.py eval "..."` executes Lua expressions or statements on the server or connected clients by sending the command payload to the in-game `middleware` package (`Packages/middleware`), which executes the chunk via `lua_run`.

Because the code evaluates inside the `middleware` package environment:
1. `Package.Require("relative/path")` attempts to load files relative to `Packages/middleware/`, failing when attempting to require scripts from target packages under test (e.g. `collider` or user packages).
2. Code evaluation lacks direct access to the target package's globals, local exports, and loaded modules without tedious manual dereferencing through `_G`.

## Proposed Solution

This improvement modifies both the `runner.py` CLI and the in-game `middleware` package:

### 1. `runner.py eval` CLI Parameter
Add an optional `--package` / `-p` option:
```bash
python3 nanos-middleware/scripts/runner.py eval --package <package_name> "..."
```
This passes `package: <package_name>` inside the middleware JSON command payload (`lua_run` command).

### 2. In-Game Middleware Package (`Packages/middleware`)
Inspired by Collider's `Collider.GetPackageEnvironment(package_name)`:
Implement a package environment getter in `Packages/middleware`:
```lua
local function GetPackageEnvironment(package_name)
    local reg = debug.getregistry()
    if not reg or not reg.environments then
        return nil
    end
    for env, _ in pairs(reg.environments) do
        if env.Package and type(env.Package.GetName) == "function" and env.Package.GetName() == package_name then
            return env
        end
    end
    return nil
end
```

When evaluating the chunk in the middleware command handler:
- If `package` is supplied:
  - Retrieve the target package environment via `GetPackageEnvironment(package_name)`.
  - Set the compiled chunk's environment (`_ENV`) to that target package's environment (or a proxy inheriting it).
  - If the target package is not found or not loaded, return an error indicating the package is not loaded.
- If `package` is omitted, retain current default behavior (evaluating in `middleware`'s environment).

## Acceptance Criteria

- [ ] `runner.py eval --package <name>` accepts the package selector and forwards it to the middleware command.
- [ ] In-game `middleware` package implements package environment lookup using `debug.getregistry().environments`.
- [ ] Evaluating with `--package <name>` runs code within the target package scope, allowing package-relative `Package.Require`.
- [ ] Omitting `--package` preserves existing default execution in the middleware package scope.
- [ ] If target package is not loaded, eval returns a structured error.
- [ ] Tests cover both CLI forwarding and in-game command handling.
