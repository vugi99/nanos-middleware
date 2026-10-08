"""Persistent exact-client timeout watcher."""

import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from nanos_middleware import Runtime, RuntimeContext

record = json.loads(sys.argv[3])
runtime = Runtime(
    RuntimeContext(
        Path(sys.argv[1]),
        Path(sys.argv[2]),
        windows_host_dir=record.get("windows_host_dir"),
    )
)
deadline = record["spawn_time"] + record["timeout"]
while True:
    records = runtime.owned_clients()
    latest = next(
        (item for item in records if item.get("run_id") == record["run_id"]), None
    )
    if latest is None:
        break
    record = latest
    if runtime.process_status(record) == "dead":
        break
    if time.time() >= deadline:
        runtime.stop_clients([record])
        break
    time.sleep(min(5, max(0.01, deadline - time.time())))
