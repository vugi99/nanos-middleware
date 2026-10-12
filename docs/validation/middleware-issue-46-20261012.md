# Issue 46 validation

Retained stdin and JSONL file sessions now flush a correlated `accepted` event
after envelope and handoff validation, before worker launch. The existing
`result` remains the completion signal. Valid close requests receive both
events; malformed or refused requests receive only their terminal result.

Regression coverage gates a worker in both transports, observes acceptance
before releasing it, and verifies final output, IDs, sequential order and
continued dispatch after malformed input. Additional coverage checks watchdog
partial output, refused handoffs and durable host callers waiting for results.
The Linux namespace handoff test verifies closing the owner session still
returns its final result after acceptance; the reader drains buffered events
before treating route removal as an uncertain outcome.

Validation on Linux with Python 3.13.5 and Ruff 0.16.9:

- `python3 scripts/tests/run_all.py -v`: 492 tests, passed; 2 platform skips.
- `ruff check --output-format=github .`: passed.
- `ruff format --check nanos_middleware tests scripts/standalone.py`: passed.
- `git diff --check`: passed.

Native Windows and real Nanos binaries were not exercised. The full suite uses
isolated temporary fixtures, including stub process and namespace integration.
