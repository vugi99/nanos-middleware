# Stale-state recovery tests

Run the dedicated matrix from the middleware repository:

```bash
python3 -m unittest discover -s scripts/tests -p test_stale_recovery.py -v
```

CI includes it automatically through `python3 scripts/tests/run_all.py -v`.
Linux and Windows run the portable matrix. Native Windows also launches real
disposable bridge processes, performs CIM inspection and pinned termination,
and authenticates requests to replacement bridges. No game is launched by this
suite; every ownership file and bridge belongs to a temporary workspace.

| State | Required result |
|---|---|
| Missing, truncated, non-object, empty, expired or future endpoint; missing token/heartbeat or invalid timestamp | Reject requests before dispatch; retain ownership. |
| Missing, corrupt or expired endpoint during bootstrap | Publish a replacement and authenticate a snapshot before reporting readiness. |
| Fresh heartbeat with unresponsive request processing | Report failure; do not launch a competing bridge. |
| No host process | Repair requires no termination. |
| One exact stale host | Terminate only its verified identity; a replacement authenticates with a new token. |
| Missing identity, changed interpreter/installation, startup-window host or multiple matches | Refuse repair and preserve ownership. |
| Foreign script/workspace | Leave the foreign process alone. |
| Healthy host or held Windows mutex | Preserve the existing endpoint and authenticated service. |
| Restart with old-token, expired, wrong-ID, malformed or scalar requests | Discard requests without execution or replies; retain orphaned working files and prior replies without replay. |
| Mixed dead server/client ownership | Archive both records intact, preserve logs and make repeated cleanup a no-op. |
| Mixed dead and unknown ownership | Preserve everything unless an operator acknowledges inspection of the foreign owner. |
| Any verified live owner, including forced cleanup | Refuse eviction before moving any records. |
| Corrupt ownership or a channel pointing to a source file | Refuse cleanup; preserve the original bytes. |
| Expired/future, foreign-workspace/context, unauthenticated or malformed retained route | Refuse handoff; preserve runtime, queued requests and replies. |

Complementary suites cover additional recovery boundaries:

- `test_windows_host.py`: initial/later heartbeat publication failures, recovered
  health during inspection, PID reuse, unconfirmed termination, failed detached
  launch confirmation and blocked WSL interoperability.
- `tests/test_stale_cleanup.py`: current-context uncertainty, foreign records,
  concurrent launch/eviction, active versus orphaned sockets and failed shutdown.
- `test_session_handoff.py` and `test_durable_session.py`: retained-owner identity,
  transport integrity and durable host health.
- `tests/test_runtime_contexts.py`, `tests/test_review_regressions.py` and
  `test_client_ownership.py`: exact client attribution, surviving children,
  uncertain launch delivery, stale watcher writes and server-helper exit races.

These checks simulate stale state and process failures. They do not reboot
Windows or stop the operator's WSL distribution. The real server/client/shared
gate remains a separate required validation step.
