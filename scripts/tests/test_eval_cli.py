"""Raw Lua source must reach the correlated transport without token rewriting."""

import io
from pathlib import Path
from unittest.mock import patch

import support  # noqa: F401
import runner
from support import SandboxTestCase


class EvalTests(SandboxTestCase):
    def test_all_eval_forms_preserve_single_line_quotes(self):
        code = 'local value = "a b"; return value'
        cases = [
            (["eval", code], "lua_run " + code),
            (["server", "eval", code], "lua_run " + code),
            (["eval", "--client", code], "client_lua_run all " + code),
            (["client", "eval", "--player", "7", code], "client_lua_run 7 " + code),
        ]
        for argv, expected in cases:
            with (
                self.subTest(argv=argv),
                patch("runner.server.execute_command", return_value=True) as execute,
            ):
                runner.main(argv)
                self.assertEqual(execute.call_args.args[0], expected)

    def test_file_and_stdin_do_not_add_a_second_lua_header(self):
        source = Path(self._sandbox_dir) / "probe.lua"
        for newline in ("\n", "\r\n"):
            code = 'return "quoted"' + newline
            source.write_bytes(code.encode("utf-8"))
            for argv in (["eval", "-f", str(source)], ["eval", "-"]):
                with (
                    self.subTest(argv=argv, newline=newline),
                    patch("sys.stdin", io.StringIO(code)),
                    patch("runner.server.execute_command", return_value=True) as execute,
                ):
                    runner.main(argv)
                    self.assertEqual(execute.call_args.args[0], "lua_run " + code)

    def test_failed_eval_returns_nonzero_and_memory_override_is_forwarded(self):
        with patch("runner.server.execute_command", return_value=False):
            with self.assertRaises(SystemExit) as failure:
                runner.main(["eval", "return )"])
            self.assertEqual(failure.exception.code, 1)
        with patch("runner.server.start_server", return_value=True) as start:
            runner.main(["server", "start", "--max-memory-mb", "512"])
            self.assertEqual(start.call_args.kwargs["max_memory_mb"], 512)

    def test_package_selector_in_every_eval_form(self):
        for prefix in (["eval"], ["server", "eval"], ["client", "eval"]):
            for flag in ("--package", "-p"):
                with self.subTest(prefix=prefix, flag=flag), patch(
                    "runner.server.execute_command", return_value=True
                ) as execute:
                    runner.main([*prefix, flag, "collider", 'return Package.GetName()'])
                    self.assertEqual(execute.call_args.kwargs["package"], "collider")

    def test_cgroup_cli_forwarding(self):
        with patch("runner.server.start_server", return_value=True) as start:
            runner.main(["server", "start", "--memory-cgroup-root", "/delegated", "--require-cgroup"])
            self.assertEqual(start.call_args.kwargs["memory_cgroup_root"], "/delegated")
            self.assertIs(start.call_args.kwargs["require_cgroup"], True)
