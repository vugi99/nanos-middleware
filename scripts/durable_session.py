#!/usr/bin/env python3
"""Opt-in Linux host session, outside disposable controller namespaces."""

import argparse
import hashlib
import json
import math
import os
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path


class DurableSession:
    def __init__(self, workspace):
        if not sys.platform.startswith("linux"):
            raise RuntimeError(
                "Durable sessions require Linux and a systemd user manager"
            )
        self.root = Path(workspace).resolve(strict=True)
        self.runner = Path(__file__).resolve().with_name("runner.py")
        key = hashlib.sha256(f"{self.root}\0{self.runner}".encode()).hexdigest()[:24]
        self.unit = f"nanos-middleware-{key}.service"
        self.directory = self.root / ".logs" / "durable-session" / key
        self.requests = self.directory / "requests.jsonl"
        self.responses = self.directory / "responses.jsonl"
        self.health = self.directory / "health.json"

    def prepare(self):
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        stat = self.directory.stat()
        if stat.st_uid != os.getuid() or stat.st_mode & 0o077:
            raise RuntimeError(
                "Durable session directory must be owned by this user with mode 0700"
            )

    def active(self):
        # Sandbox callers need neither the host bus nor visibility of its PIDs.
        try:
            health = json.loads(self.health.read_text(encoding="utf-8"))
            return (
                isinstance(health, dict)
                and health.get("unit") == self.unit
                and health.get("workspace") == str(self.root)
                and 0 <= time.time() - health["updated"] < 5
            )
        except (OSError, ValueError, KeyError, TypeError):
            return False

    def dispatch(self, line, workspace, emit=None):
        import runner

        request = None
        try:
            request = json.loads(line)
            expected = (
                request.get("expected_server_port")
                if isinstance(request, dict)
                else None
            )
            if expected is not None:
                if (
                    isinstance(expected, bool)
                    or not isinstance(expected, int)
                    or not 1 <= expected <= 65535
                ):
                    raise ValueError(
                        "Expected server port must be an integer from 1 to 65535"
                    )
                argv = request.get("argv", [])
                prefix = []
                for index, arg in enumerate(argv):
                    if arg == "--client-context" and index + 1 < len(argv):
                        prefix = [arg, argv[index + 1]]
                        break
                    if isinstance(arg, str) and arg.startswith("--client-context="):
                        prefix = [arg]
                        break
                status, _ = runner.dispatch_session_request(
                    json.dumps({"argv": prefix + ["status"]}), workspace
                )
                if status["exit_code"] != 0:
                    raise ValueError(
                        "Cannot verify owned server status: " + status["output"]
                    )
                actual = json.loads(status["output"])["server"]
                if actual["state"] != "RUNNING" or actual["udp_port"] != expected:
                    raise ValueError(
                        f"SERVER_REATTACH_REFUSED: expected running owned port {expected}; observed {actual}"
                    )
        except (ValueError, KeyError, TypeError) as exc:
            return {
                "event": "result",
                "id": request.get("id") if isinstance(request, dict) else None,
                "exit_code": 2,
                "output": str(exc) + "\n",
            }, False
        return runner.dispatch_session_request(line, workspace, emit=emit)

    def serve(self):
        import session_transport

        self.prepare()
        finished = threading.Event()

        def heartbeat():
            while not finished.is_set():
                temporary = self.health.with_suffix(".tmp")
                temporary.write_text(
                    json.dumps(
                        {
                            "unit": self.unit,
                            "workspace": str(self.root),
                            "updated": time.time(),
                            "pid": os.getpid(),
                            "pid_namespace": os.readlink("/proc/self/ns/pid"),
                        }
                    ),
                    encoding="utf-8",
                )
                os.replace(temporary, self.health)
                finished.wait(1)

        thread = threading.Thread(target=heartbeat, daemon=True)
        thread.start()
        try:
            session_transport.run_file_session(
                self.root,
                self.requests,
                self.responses,
                self.dispatch,
            )
        finally:
            finished.set()
            thread.join(timeout=2)
            self.health.unlink(missing_ok=True)

    def restart_owned_unit(self):
        """A failed transient unit can remain loaded while its engine is alive."""
        inspected = subprocess.run(
            [
                "systemctl",
                "--user",
                "show",
                self.unit,
                "--property=LoadState",
                "--property=Transient",
                "--property=ExecStart",
                "--property=WorkingDirectory",
                "--property=KillMode",
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )
        properties = dict(
            line.split("=", 1) for line in inspected.stdout.splitlines() if "=" in line
        )
        expected = (
            "argv[]="
            + " ".join(
                [
                    sys.executable,
                    str(Path(__file__).resolve()),
                    "--workspace",
                    str(self.root),
                    "serve",
                ]
            )
            + " ;"
        )
        if (
            inspected.returncode
            or properties.get("LoadState") != "loaded"
            or properties.get("Transient") != "yes"
            or properties.get("WorkingDirectory") != str(self.root)
            or properties.get("KillMode") != "process"
            or expected not in properties.get("ExecStart", "")
        ):
            raise RuntimeError(
                "Host session bootstrap failed; existing unit identity could not be verified. Inspect it from the host context; no sandbox fallback"
            )
        restarted = subprocess.run(
            ["systemctl", "--user", "start", self.unit],
            capture_output=True,
            text=True,
            timeout=20,
        )
        if restarted.returncode:
            raise RuntimeError(
                "Verified host session restart failed: " + restarted.stderr.strip()
            )

    def start(self):
        """The user manager starts the broker in its own host namespace."""
        self.prepare()
        if self.active():
            self.request(["--help"], timeout=20)
            return
        result = subprocess.run(
            [
                "systemd-run",
                "--user",
                "--collect",
                f"--unit={self.unit}",
                "--property=Type=exec",
                "--property=KillMode=process",
                f"--property=WorkingDirectory={self.root}",
                sys.executable,
                str(Path(__file__).resolve()),
                "--workspace",
                str(self.root),
                "serve",
            ],
            capture_output=True,
            text=True,
            timeout=20,
        )
        if result.returncode:
            self.restart_owned_unit()
        # A dispatch proves the session loop is ready, rather than only trusting the unit.
        deadline = time.monotonic() + 20
        while not self.active():
            if time.monotonic() >= deadline:
                raise RuntimeError(
                    "Host session did not become ready; inspect the user service journal"
                )
            time.sleep(0.05)
        self.request(["--help"], timeout=20)

    def request(
        self,
        argv,
        *,
        stdin="",
        timeout=190,
        worker_timeout=180,
        expected_server_port=None,
    ):
        """Serialize callers; never replay a command after uncertain delivery."""
        import fcntl

        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("Request timeout must be positive and finite")
        if not math.isfinite(worker_timeout) or not 0 < worker_timeout <= 86400:
            raise ValueError(
                "Worker timeout must be positive and at most 86400 seconds"
            )
        self.prepare()
        deadline = time.monotonic() + timeout
        with (self.directory / "controller.lock").open("a+b") as locked:
            while True:
                try:
                    fcntl.flock(locked, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise RuntimeError(
                            "Host session busy; request was not submitted"
                        )
                    time.sleep(0.05)
            if not self.active():
                raise RuntimeError(
                    "Host session is not active; bootstrap it from an authorized host context"
                )
            request_id = uuid.uuid4().hex
            payload = (
                json.dumps(
                    {
                        "id": request_id,
                        "argv": argv,
                        "stdin": stdin,
                        "timeout": worker_timeout,
                        "expected_server_port": expected_server_port,
                    }
                ).encode()
                + b"\n"
            )
            if len(payload) > 1024 * 1024:
                raise ValueError("Host session request exceeds 1 MiB")
            self.responses.touch(exist_ok=True)
            with self.responses.open("rb") as replies:
                replies.seek(0, os.SEEK_END)
                with self.requests.open("ab") as output:
                    # Complete an interrupted writer's line before appending our own.
                    with self.requests.open("rb") as previous:
                        previous.seek(0, os.SEEK_END)
                        if previous.tell():
                            previous.seek(-1, os.SEEK_END)
                            if previous.read(1) != b"\n":
                                output.write(b"\n")
                    output.write(payload)
                    output.flush()
                    os.fsync(output.fileno())
                pending = b""
                while time.monotonic() < deadline:
                    chunk = replies.readline()
                    if chunk:
                        pending += chunk
                        if not pending.endswith(b"\n"):
                            continue
                        try:
                            reply = json.loads(pending)
                        except ValueError:
                            pending = b""
                            continue
                        pending = b""
                        if (
                            isinstance(reply, dict)
                            and reply.get("event") == "result"
                            and reply.get("id") == request_id
                        ):
                            return reply
                    else:
                        time.sleep(0.05)
            raise RuntimeError(
                f"HOST_SESSION_TIMEOUT: delivery/completion unknown for {request_id}; inspect responses.jsonl before retrying"
            )


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", required=True)
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("start", help="Bootstrap through the host systemd user manager")
    sub.add_parser("serve", help="Internal host worker; use start to bootstrap")
    sub.add_parser(
        "status", help="Show the durable host session and transport location"
    )
    request = sub.add_parser(
        "request", help="Dispatch runner arguments in the host namespace"
    )
    request.add_argument("--timeout", type=float, default=190)
    request.add_argument("--worker-timeout", type=float, default=180)
    request.add_argument(
        "--expect-server-port",
        type=int,
        help="Refuse dispatch unless the owned live server matches this port",
    )
    request.add_argument("--stdin-file", help="UTF-8 source file, or - for stdin")
    request.add_argument("argv", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    try:
        session = DurableSession(args.workspace)
        if args.action == "serve":
            session.serve()
            return 0
        if args.action == "start":
            session.start()
        if args.action in ("start", "status"):
            print(
                json.dumps(
                    {
                        "state": "RUNNING(detached)" if session.active() else "STOPPED",
                        "unit": session.unit,
                        "workspace": str(session.root),
                        "transport": str(session.directory),
                    }
                )
            )
            return 0
        command = args.argv[1:] if args.argv[:1] == ["--"] else args.argv
        if not command:
            raise ValueError("Supply runner arguments after request --")
        stdin = ""
        if args.stdin_file:
            stdin = (
                sys.stdin.read()
                if args.stdin_file == "-"
                else Path(args.stdin_file).read_text(encoding="utf-8")
            )
        reply = session.request(
            command,
            stdin=stdin,
            timeout=args.timeout,
            worker_timeout=args.worker_timeout,
            expected_server_port=args.expect_server_port,
        )
        print(reply["output"], end="")
        return reply["exit_code"]
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        print(str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
