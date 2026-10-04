"""Explicit operator acknowledgement for an irrecoverable client record."""

import argparse
import time
from pathlib import Path

from .runtime import Runtime, RuntimeContext, RuntimeError, _read, _write


def abandon_client(context, run_id, reason, *, processes_checked=False):
    if not processes_checked or not reason.strip():
        raise ValueError(
            "Manual process inspection acknowledgement and a reason are required"
        )
    runtime = Runtime(context)
    records = _read(runtime.clients_path, [])
    record = next((r for r in records if r.get("run_id") == run_id), None)
    if record is None:
        raise RuntimeError("No matching client ownership record")
    if record.get("context") != str(context.state_dir) or record.get("root") != str(
        context.root
    ):
        raise RuntimeError("Client record belongs to another context")
    history = _read(runtime.client_history_path, [])
    history.append(
        dict(
            record,
            stop_status="abandoned",
            abandoned_at=time.time(),
            abandonment_reason=reason.strip(),
        )
    )
    # The tombstone precedes removal so a delayed watcher cannot adopt/stop it.
    _write(runtime.client_history_path, history)
    _write(runtime.clients_path, [r for r in records if r.get("run_id") != run_id])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--state-dir", type=Path, required=True)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--reason", required=True)
    parser.add_argument("--acknowledge-processes-checked", action="store_true")
    args = parser.parse_args()
    if not args.state_dir.is_dir():
        parser.error("State directory does not exist")
    try:
        abandon_client(
            RuntimeContext(args.root, args.state_dir),
            args.run_id,
            args.reason,
            processes_checked=args.acknowledge_processes_checked,
        )
    except (OSError, ValueError, RuntimeError) as error:
        parser.error(str(error))
    print("Client record abandoned; diagnostic evidence retained.")


if __name__ == "__main__":
    main()
