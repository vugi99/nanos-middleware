"""Issue #70: staged client probe sources beyond the 8192-byte inline bound."""

import hashlib
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import patch

from nanos_middleware import InputValidationError, Runtime, RuntimeContext
from nanos_middleware.commands import (
    DIAGNOSTIC_ARGUMENT_LIMIT,
    STAGED_PROBE_PATH_LIMIT,
    artifact_reference,
    parse_staged_client_command,
    resolve_staged_probe,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))


class StagedProbeResolutionTests(unittest.TestCase):
    """Staged client probe paths stay package-scoped, bounded, and hashed."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "server"
        self.packages = self.root / "Packages"
        (self.packages / "my-pkg" / "Client" / "Sub").mkdir(parents=True)
        (self.packages / "my-pkg" / "Shared").mkdir(parents=True)
        (self.packages / "my-pkg" / "Server").mkdir(parents=True)

    def _write_probe(self, rel_path, content):
        target = self.packages / rel_path
        target.write_bytes(content)
        return target, hashlib.sha256(content).hexdigest()

    def test_large_probe_beyond_inline_bound_resolves_with_digest(self):
        comment = "-- " + ("detailed probe comment " * 500) + "\n"
        body = (comment + 'return "staged-ok"\n').encode("utf-8")
        self.assertGreater(len(body), DIAGNOSTIC_ARGUMENT_LIMIT)
        _, digest = self._write_probe("my-pkg/Client/Sub/Probe.lua", body)

        loader, meta = resolve_staged_probe(
            "Packages/my-pkg/Client/Sub/Probe.lua", self.root
        )
        self.assertEqual(
            loader, 'return Package.LoadFile("my-pkg/Client/Sub/Probe.lua")()'
        )
        self.assertLess(len(loader.encode("utf-8")), 128)
        self.assertEqual(meta["kind"], "staged_file")
        self.assertEqual(meta["path"], "Packages/my-pkg/Client/Sub/Probe.lua")
        self.assertEqual(meta["load_path"], "my-pkg/Client/Sub/Probe.lua")
        self.assertEqual(meta["package"], "my-pkg")
        self.assertEqual(meta["scope"], "Client")
        self.assertEqual(meta["bytes"], len(body))
        self.assertEqual(meta["sha256"], digest)
        self.assertEqual(meta["digest"], f"sha256:{digest}")
        self.assertEqual(meta["digest_source"], "server_staged_file")
        self.assertEqual(meta["client_sync"], "unverified_without_reload")

    def test_accepts_shared_package_relative_backslashes_and_absolute_paths(self):
        body = b"return 42\n"
        probe_path, digest = self._write_probe("my-pkg/Shared/Check.lua", body)

        for raw, pkg in (
            ("Packages/my-pkg/Shared/Check.lua", None),
            (r"Packages\my-pkg\Shared\Check.lua", None),
            ("my-pkg/Shared/Check.lua", None),
            ("Shared/Check.lua", "my-pkg"),
            ("./Packages/my-pkg/Shared/Check.lua", "my-pkg"),
            (str(probe_path), None),
        ):
            loader, meta = resolve_staged_probe(raw, self.root, package=pkg)
            self.assertEqual(
                loader, 'return Package.LoadFile("my-pkg/Shared/Check.lua")()'
            )
            self.assertEqual(meta["sha256"], digest)
            self.assertEqual(meta["path"], "Packages/my-pkg/Shared/Check.lua")

    def test_rejects_server_scope_and_missing_package_on_relative_path(self):
        self._write_probe("my-pkg/Server/Only.lua", b"return 1\n")
        self._write_probe("my-pkg/Client/Ok.lua", b"return 1\n")

        with self.assertRaisesRegex(InputValidationError, "Server/"):
            resolve_staged_probe("Packages/my-pkg/Server/Only.lua", self.root)

        with self.assertRaisesRegex(InputValidationError, "requires 'package'"):
            resolve_staged_probe("Client/Ok.lua", self.root)

        with self.assertRaisesRegex(InputValidationError, "Client or Shared"):
            resolve_staged_probe("Packages/my-pkg/Other/Ok.lua", self.root)

    def test_rejects_traversal_outside_packages_and_bad_extensions(self):
        outside = Path(self.temp.name) / "outside.lua"
        outside.write_bytes(b"return 1\n")
        self._write_probe("my-pkg/Client/Notes.txt", b"hello\n")

        for bad in (
            "",
            "   ",
            "Packages/my-pkg/Client/../Server/Only.lua",
            "../outside.lua",
            str(outside),
            "Packages/my-pkg/Client/Notes.txt",
            "Packages/my-pkg/Probe.lua",
            'Packages/my-pkg/Client/bad"quote.lua',
            "Packages/my-pkg/Client/Missing.lua",
            "Packages/my-pkg/Client",
            "Packages/bad pkg/Client/Ok.lua",
            "Packages/my-pkg/Client/a\x00b.lua",
            "Packages/my-pkg/Client/" + "a" * STAGED_PROBE_PATH_LIMIT + ".lua",
        ):
            with self.assertRaises(
                InputValidationError, msg=f"expected rejection: {bad!r}"
            ):
                resolve_staged_probe(bad, self.root)

    def test_rejects_symlink_escaping_package_directory(self):
        outside = Path(self.temp.name) / "secret.lua"
        outside.write_bytes(b"return 'secret'\n")
        link = self.packages / "my-pkg" / "Client" / "escape.lua"
        try:
            os.symlink(outside, link)
        except (OSError, NotImplementedError) as exc:
            self.skipTest(f"symlinks unavailable: {exc}")
        with self.assertRaisesRegex(InputValidationError, "escapes package"):
            resolve_staged_probe("Packages/my-pkg/Client/escape.lua", self.root)

    def test_rejects_oversized_and_non_utf8_files(self):
        self._write_probe("my-pkg/Client/Big.lua", b"x" * 2048)
        self._write_probe("my-pkg/Client/Bin.lua", b"\xff\xfe\x00\x01")

        with self.assertRaisesRegex(InputValidationError, "exceeds 1024 bytes"):
            resolve_staged_probe(
                "Packages/my-pkg/Client/Big.lua", self.root, max_bytes=1024
            )
        with self.assertRaisesRegex(InputValidationError, "not valid UTF-8"):
            resolve_staged_probe("Packages/my-pkg/Client/Bin.lua", self.root)

    def test_artifact_reference_does_not_duplicate_package_prefix(self):
        self.assertEqual(
            artifact_reference("my-pkg/Client/Probe.lua", package="my-pkg"),
            "Packages/my-pkg/Client/Probe.lua",
        )
        self.assertEqual(
            artifact_reference("Client/Probe.lua", package="my-pkg"),
            "Packages/my-pkg/Client/Probe.lua",
        )


class StagedCommandHeaderTests(unittest.TestCase):
    """Only client_lua_run headers without inline source accept staged probes."""

    def test_valid_headers(self):
        self.assertEqual(parse_staged_client_command("client_lua_run"), "all")
        self.assertEqual(parse_staged_client_command("client_lua_run all"), "all")
        self.assertEqual(parse_staged_client_command("client_lua_run 7"), "7")

    def test_invalid_headers(self):
        for bad in (
            "",
            "lua_run",
            "lua_run return 1",
            "client_lua_run 0",
            "client_lua_run 7 return 1",
            "client_lua_run all return 1",
            "client_lua_run return 1",
        ):
            with self.assertRaises(InputValidationError, msg=bad):
                parse_staged_client_command(bad)


class RuntimeStagedProbeTests(unittest.TestCase):
    """Runtime.execute_report runs staged client probes with correlation and provenance."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "server"
        self.state = Path(self.temp.name) / "state"
        self.state.mkdir(parents=True)
        (self.root / "Packages" / "probe-pkg" / "Client").mkdir(parents=True)
        self.log_path = self.state / "server_stdout.log"
        self.log_path.write_text("", encoding="utf-8")
        self.runtime = Runtime(RuntimeContext(self.root, self.state))
        self.run_record = {
            "run_id": "run-staged-1",
            "log": str(self.log_path),
        }

    def _run_with_reply(self, command, *, staged_probe, report_factory, package=None):
        sent_requests = []

        def fake_execute(cmd, **kwargs):
            cursor = self.runtime.checkpoint()
            if cmd.startswith("middleware_command "):
                req = json.loads(bytes.fromhex(cmd.split()[1]).decode("utf-8"))
                sent_requests.append(req)
                if req["command"] == "list_players":
                    reply = {
                        "id": req["id"],
                        "command": "list_players",
                        "ok": True,
                        "status": "completed",
                        "output": (
                            "=== Connected Players (1) ===\n"
                            "  - ID: 7 | Name: Alice | Ping: 12\n"
                        ),
                        "truncated": False,
                    }
                else:
                    reply = report_factory(req)
                with open(self.log_path, "a", encoding="utf-8") as handle:
                    handle.write(
                        f"2026-12-17 16:00:00 SCRIPT [middleware] "
                        f"COMMAND_END {req['id']} {json.dumps(reply)}\n"
                    )
            return cursor

        def fake_wait(kind, *, pattern=None, cursor=None, **kwargs):
            return {"matched_line": pattern, "checkpoint": cursor}

        with (
            patch.object(self.runtime, "execute", side_effect=fake_execute),
            patch.object(self.runtime, "wait", side_effect=fake_wait),
            patch.object(self.runtime, "_owned_run", return_value=self.run_record),
            patch.object(
                self.runtime,
                "checkpoint",
                side_effect=lambda: {
                    "run_id": "run-staged-1",
                    "offset": self.log_path.stat().st_size,
                },
            ),
            patch.object(
                self.runtime,
                "logs",
                side_effect=lambda cursor=None, **kw: self.log_path.read_text(
                    encoding="utf-8"
                )[(cursor or {}).get("offset", 0) :],
            ),
        ):
            result = self.runtime.execute_report(
                command, package=package, staged_probe=staged_probe, timeout=15
            )
        return result, sent_requests

    def test_large_staged_probe_executes_and_returns_source_digest(self):
        source = ("-- " + "comment " * 1500 + '\nreturn "ok-from-staged"\n').encode(
            "utf-8"
        )
        self.assertGreater(len(source), DIAGNOSTIC_ARGUMENT_LIMIT)
        (self.root / "Packages" / "probe-pkg" / "Client" / "Large.lua").write_bytes(
            source
        )
        expected_sha = hashlib.sha256(source).hexdigest()

        result, requests = self._run_with_reply(
            "client_lua_run 7",
            package="probe-pkg",
            staged_probe="Client/Large.lua",
            report_factory=lambda req: {
                "id": req["id"],
                "command": "client_lua_run",
                "ok": True,
                "status": "completed",
                "output": "",
                "truncated": False,
                "clients": [{"player": 7, "ok": True, "output": "ok-from-staged"}],
            },
        )
        client_reqs = [r for r in requests if r["command"] == "client_lua_run"]
        self.assertEqual(len(client_reqs), 1)
        self.assertEqual(
            client_reqs[0]["args"],
            ["7", 'return Package.LoadFile("probe-pkg/Client/Large.lua")()'],
        )
        self.assertEqual(client_reqs[0]["package"], "probe-pkg")
        self.assertEqual(result["status"], "completed")
        self.assertIs(result["truncated"], False)
        self.assertNotIn("incomplete", result)
        self.assertEqual(
            result["staged_source"]["path"], "Packages/probe-pkg/Client/Large.lua"
        )
        self.assertEqual(result["staged_source"]["sha256"], expected_sha)
        self.assertEqual(result["staged_source"]["bytes"], len(source))
        self.assertEqual(result["report"]["staged_source"], result["staged_source"])

    def test_truncated_staged_probe_reply_is_marked_incomplete(self):
        (self.root / "Packages" / "probe-pkg" / "Client" / "Chatty.lua").write_bytes(
            b'return string.rep("x", 2000)\n'
        )
        result, _ = self._run_with_reply(
            "client_lua_run all",
            staged_probe="Packages/probe-pkg/Client/Chatty.lua",
            report_factory=lambda req: {
                "id": req["id"],
                "command": "client_lua_run",
                "ok": True,
                "status": "completed",
                "output": "",
                "truncated": True,
                "clients": [{"player": 7, "ok": True, "output": "x" * 512}],
            },
        )
        self.assertIs(result["truncated"], True)
        self.assertIs(result["incomplete"], True)
        self.assertIs(result["report"]["truncated"], True)
        self.assertIs(result["report"]["incomplete"], True)
        self.assertTrue(result["client_output"]["truncation"]["any"])
        self.assertEqual(
            result["staged_source"]["path"], "Packages/probe-pkg/Client/Chatty.lua"
        )


class RunnerCliStagedTests(unittest.TestCase):
    """CLI routes --staged cleanly and rejects invalid flag combinations."""

    def test_eval_staged_requires_client_target_and_forbids_inline(self):
        import runner

        with patch.object(runner.server, "execute_command", return_value=True) as mock:
            with patch("standalone.install", return_value=None):
                runner.main(
                    ["client", "eval", "--staged", "Packages/p/Client/Probe.lua"]
                )
        mock.assert_called_once()
        args, kwargs = mock.call_args
        self.assertEqual(args[0], "client_lua_run all")
        self.assertEqual(kwargs["staged_probe"], "Packages/p/Client/Probe.lua")

        with patch.object(runner.server, "execute_command", return_value=True) as mock:
            with patch("standalone.install", return_value=None):
                runner.main(
                    [
                        "exec",
                        "--staged",
                        "Packages/p/Client/Probe.lua",
                        "client_lua_run",
                        "7",
                    ]
                )
        mock.assert_called_once()
        args, kwargs = mock.call_args
        self.assertEqual(args[0], "client_lua_run 7")
        self.assertEqual(kwargs["staged_probe"], "Packages/p/Client/Probe.lua")

        for bad_argv in (
            ["eval", "--staged", "Packages/p/Client/Probe.lua"],
            ["client", "eval", "--staged", "Packages/p/Client/Probe.lua", "return 1"],
            ["exec", "--staged", "Packages/p/Client/Probe.lua", "--file", "x.lua"],
            ["exec", "--staged", "Packages/p/Client/Probe.lua", "--lua"],
        ):
            with self.assertRaises(SystemExit) as exited:
                with patch("standalone.install", return_value=None):
                    runner.main(bad_argv)
            self.assertNotEqual(exited.exception.code, 0)

    def test_report_result_diagnostics_prints_staged_source_on_stderr(self):
        import standalone

        buf = io.StringIO()
        with redirect_stderr(buf):
            standalone.report_result_diagnostics(
                {
                    "staged_source": {
                        "path": "Packages/p/Client/Probe.lua",
                        "bytes": 12000,
                        "digest": "sha256:" + "a" * 64,
                        "digest_source": "server_staged_file",
                    }
                }
            )
        text = buf.getvalue()
        self.assertIn("[staged source]", text)
        self.assertIn("Packages/p/Client/Probe.lua", text)
        self.assertIn("sha256:" + "a" * 64, text)


if __name__ == "__main__":
    unittest.main()
