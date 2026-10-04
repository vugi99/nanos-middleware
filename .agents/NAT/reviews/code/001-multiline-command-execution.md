# Code Review 001: Multiline command execution
**Created At**: 2026-10-04
**Analyst**: AI Agent
**Scope**: Commit dcde30140b0e00ff2d8d6a6e84408a38b582d391 and its corrective follow-up.

## Executive Summary
- Standards: Critical: 0, Major: 1, Minor: 0, NITs: 0
- Spec: Critical: 0, Major: 3, Minor: 1, NITs: 0
- Tests: Critical: 0, Major: 0, Minor: 1, NITs: 0
- Six findings identified; all addressed in the follow-up. Status: Done.

Locations below refer to the reviewed commit, before replacement.

## Standards Findings
1. **Major — guessed console boundaries execute Lua data as commands** (`scripts/server.py:530-534,575`). The fixed command list treats `players[1] = 42` as a console command and scans inside long strings/comments. `lua_run\nlocal s = [[\nstop\n]]\nreturn s` emits a standalone server stop command. Custom registered commands are also absent from the list. Resolved by removing command guessing: a Lua header owns the entire remaining request; ordinary console batches stay line-oriented.

## Spec Findings
2. **Major — long strings change value** (`scripts/server.py:484-486`). Converting `[[C:\temp\new]]` to a short string activates backslash escapes. Resolved by byte encoding the complete source rather than rewriting string literals.
3. **Major — newline heuristics change valid Lua syntax** (`scripts/server.py:519-524`). Inserting semicolons breaks `print(\n(1 + 2)\n)` and changes continuation calls such as `return f\n(42)`. Resolved by delegating parsing to Lua through `load`.
4. **Major — escaped physical newlines become invalid escapes** (`scripts/server.py:446-451,515-517`). A quoted string containing backslash plus physical newline is flattened into backslash plus space. Resolved by preserving every source byte.
5. **Minor — explicit Lua input can be mistaken for a console header** (`scripts/runner.py:59`). A file or forced Lua expression beginning with `lua_run()` or `lua_run = ...` can lose the required execution prefix. Resolved by treating forced inline input and headerless Lua file/stdin input as source; routing headers belong to positional arguments accompanying external source.

## Tests Findings
6. **Minor — text shape assertions omit semantic failures** (`scripts/tests/test_server.py:245-290`). Tests pass despite the preceding defects, and the semicolon test enshrines a parse-changing transformation. Resolved with UTF-8 byte round trips covering command-like identifiers, long strings/comments, backslashes, physical escaped newlines, continuation expressions, CRLF, Unicode, NUL, routing and idempotence. Added CLI error and source/routing tests.

## Recommendations
The corrective implementation sends a single-line `return assert(load(encoded_source, "=middleware", "t", _ENV))()` wrapper. Fixed-width decimal escapes preserve UTF-8 source bytes; Lua parses the original source. The wrapper forwards multiple return values and uses the execution environment. It adds approximately four encoded characters per source byte. Send console commands and Lua scripts in separate requests; mixed-mode boundaries are deliberately explicit.

## Validation
- Baseline review agent: 219 tests passed.
- Replacement review agent: full suite, 217 tests passed in 17.017 seconds.
- Final local unit verification after the inline-source refinement: 212 tests passed; excludes the socket sandbox tier.
- A local full-suite invocation encountered three IPC sandbox failures; a socket capability probe confirmed `PermissionError: [Errno 1] Operation not permitted`. The review agent's full run passed.
- Source transport checks do not constitute a live Nanos engine or independent Lua execution check. No Lua runtime or Ruff is installed; installing temporary validation tools failed because dependency download DNS was unavailable. Ruff and live multiline execution remain unverified.
