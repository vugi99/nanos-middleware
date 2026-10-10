# Support --tail flag alias for --lines in runner.py logs

- **GitHub Issue**: [#33](https://github.com/vugi99/nanos-middleware/issues/33)
- **Status**: Open
- **GitHub State**: OPEN
- **Category**: Enhancement
- **Created At**: 2026-10-10T17:02:13Z
- **Updated At**: 2026-10-10

## Original Report

## Problem Description

Standard UNIX CLI conventions and utilities (e.g. `tail -n 30` or `docker logs --tail 30`) commonly use `--tail <n>` to read the end of log files.

Running:
```bash
python3 nanos-middleware/scripts/runner.py logs --tail 30
```
currently fails with:
```
runner.py: error: unrecognized arguments: --tail 30
```
because `runner.py logs` only accepts `--lines LINES`.

## Proposed Solution

In `scripts/runner.py`, add `--tail` as an argument alias for `--lines`:
```python
parser.add_argument('--lines', '--tail', dest='lines', type=int, default=50, help='Number of lines to read (default: 50)')
```
This improves CLI usability and ergonomic alignment without breaking existing scripts that pass `--lines`.

## Acceptance Criteria

- [ ] `runner.py logs --tail <n>` functions identically to `runner.py logs --lines <n>`.
- [ ] Existing `--lines` option remains supported.
- [ ] Unit tests cover both `--tail` and `--lines` argument variants.
