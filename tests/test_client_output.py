"""Attributed client output retention: the channel, paging and truncation marks."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import nanos_middleware.client_output
from nanos_middleware import Runtime, RuntimeContext
from nanos_middleware import RuntimeError as MiddlewareRuntimeError
from nanos_middleware.client_output import (
    CLIENT_ENTRY_CHAR_LIMIT,
    CLIENT_REPLY_BYTE_LIMIT,
    ClientOutputStore,
    UnretainedArtifact,
    attribute_lines,
    client_blocks,
    mark_truncation,
    parse_client_lua_result,
    strip_nul_padding,
    truncation_summary,
)


def result_line(request_id, player, output, ok=True):
    body = json.dumps({"output": output})
    return f"ClientLuaResult {request_id} player={player} ok={str(ok).lower()} {body}"


def error_block(player, name, body):
    return (
        f"Client runtime error from {name} (ID: {player}):\n"
        f"  [Origin: runtime, Severity: Error, Seq: 1, Captured: 1 ms (client), "
        f"Sent: 2 ms (client), Received: 3 ms (server)]\n"
        f"  [Context: unknown]\n{body}"
    )


class ParserTests(unittest.TestCase):
    def test_result_line_keeps_client_identity_and_bounded_output(self):
        parsed = parse_client_lua_result(result_line("a" * 32, 7, "hello"))
        self.assertEqual(parsed["player"], 7)
        self.assertEqual(parsed["output"], "hello")
        self.assertTrue(parsed["ok"])
        self.assertEqual(parsed["nul_removed"], 0)
        self.assertEqual(parse_client_lua_result("nothing to see"), None)
        self.assertEqual(
            parse_client_lua_result("ClientLuaResult zz player=1 ok=true {}"), None
        )

    def test_forwarded_block_is_attributed_to_the_echoed_player(self):
        lines = [
            *error_block(2, "Alice", "traceback text [truncated]").splitlines(),
            "SUCCESS  next unrelated line",
        ]
        blocks = client_blocks(lines)
        self.assertEqual(len(blocks), 1)
        self.assertEqual(blocks[0]["player"], 2)
        self.assertEqual(blocks[0]["player_name"], "Alice")
        self.assertEqual(blocks[0]["boundary"], "line")
        self.assertNotIn("next unrelated line", blocks[0]["text"])

    def test_blocks_stop_before_the_next_client_record(self):
        lines = (
            error_block(2, "Alice", "body").splitlines()
            + error_block(3, "Bob", "other").splitlines()
        )
        blocks = client_blocks(lines)
        self.assertEqual([block["player"] for block in blocks], [2, 3])
        self.assertNotIn("Bob", blocks[0]["text"])

    def test_stamped_forwarded_blocks_stop_at_engine_records(self):
        text = "2026-10-10 11:40:07   S_ERR  [middleware] " + error_block(
            6, "Voltaism", "trace"
        )
        text += "\n2026-10-10 11:40:08 INFO unrelated record\n"
        entries = list(attribute_lines(text))
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["player"], 6)
        self.assertNotIn("unrelated record", entries[0]["text"])

    def test_unicode_bridge_bound_includes_trimmed_utf8_suffix(self):
        for value in ("é" * 256, "€" * 170, "😀" * 127 + "a"):
            with self.subTest(value=value):
                self.assertIsNone(mark_truncation(value)[0])
                entry = list(attribute_lines(result_line("a" * 32, 7, value)))[0]
                self.assertIsNone(entry["truncated"])
        self.assertFalse(mark_truncation("é" * 250)[0])

    def test_zero_padding_is_removed_and_reported(self):
        text, removed = strip_nul_padding("ClientLuaResult\x00 ok\x00")
        self.assertEqual(text, "ClientLuaResult ok")
        self.assertEqual(removed, 2)
        self.assertEqual(strip_nul_padding("clean"), ("clean", 0))

    def test_truncation_marks_are_tri_state(self):
        self.assertEqual(
            mark_truncation("value" + " [truncated]")[0:2],
            (True, "truncation_marker"),
        )
        self.assertEqual(
            mark_truncation("x" * CLIENT_ENTRY_CHAR_LIMIT)[0:2],
            (
                None,
                "at_or_above_bridge_entry_limit",
            ),
        )
        self.assertEqual(
            mark_truncation("short", composite_truncated=True)[0:2],
            (None, "unattributed_composite_flag"),
        )
        self.assertEqual(
            mark_truncation("short", nul_removed=3)[0:2], (True, "nul_padded_record")
        )
        self.assertEqual(
            mark_truncation("short")[0:2], (False, "within_bridge_entry_limit")
        )

    def test_summary_never_claims_missing_text_was_read(self):
        entries = [
            {"truncated": True, "truncation_evidence": "truncation_marker"},
            {"truncated": False, "truncation_evidence": "within_bridge_entry_limit"},
        ]
        summary = truncation_summary(entries)
        self.assertTrue(summary["any"])
        self.assertTrue(summary["proven"])
        self.assertIn("never transmitted", summary["detail"])

    def test_attribute_lines_marks_nul_padded_records_incomplete(self):
        entries = list(attribute_lines(result_line("b" * 32, 4, "va\x00lue") + "\n"))
        self.assertEqual(len(entries), 1)
        self.assertTrue(entries[0]["truncated"])
        self.assertEqual(entries[0]["truncation_evidence"], "nul_padded_record")
        padded = list(attribute_lines(result_line("c" * 32, 5, "value") + "\x00\x00\n"))
        self.assertTrue(padded[0]["truncated"])
        self.assertEqual(padded[0]["truncation_evidence"], "nul_padded_record")
        self.assertNotIn("\x00", padded[0]["text"])


class StoreTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name) / "client_output"
        self.store = ClientOutputStore(self.directory, retention=2)

    def retain(self, request_id, players, *, truncated=False, output="value"):
        return self.store.retain_probe(
            run_id="run-a",
            request_id=request_id,
            command="client_lua_run",
            target="all",
            clients=[
                {"player": player, "ok": True, "output": output} for player in players
            ],
            composite_truncated=truncated,
            composite_output="command output",
        )

    def test_probe_retention_pages_the_full_received_result(self):
        record = self.retain("c" * 32, [1], output="x" * 4000)
        pages = []
        page = self.store.page(record, max_bytes=512, head=True)
        while True:
            pages.append(page["output"])
            if not page["has_more"]:
                break
            page = self.store.read(page["cursor"], 512)[1]
        retained = "".join(pages)
        expected = "command output" + chr(10) + "x" * 4000 + chr(10)
        # Paging must reproduce what was received. The comparison normalises CRLF and
        # the length check accounts for exactly those two extra characters, so a
        # platform newline convention is neither required nor able to hide truncation.
        # Retention normalises captured newlines, so the page reproduces the received
        # capture exactly and this needs no platform-specific allowance.
        self.assertEqual(retained, expected)
        self.assertIn("x" * 4000, retained)
        self.assertFalse(
            self.store.page(record, max_bytes=512, head=True)["truncated_before"]
        )

    def test_unicode_correlated_returns_keep_unknown_completeness(self):
        for value in ("é" * 256, "€" * 170, "😀" * 127 + "a"):
            record = self.retain("f" * 32, [1], output=value)
            entry = record["entries"][1]
            self.assertEqual(entry["retained_bytes"], len(value.encode("utf-8")))
            self.assertIsNone(entry["truncated"])
            self.assertEqual(entry["remainder"], "unknown")

    def test_per_entry_truncation_is_marked_only_on_affected_entries(self):
        record = self.store.retain_probe(
            run_id="run-a",
            request_id="d" * 32,
            command="client_lua_run",
            target="all",
            clients=[
                {"player": 1, "ok": True, "output": "y" * CLIENT_ENTRY_CHAR_LIMIT},
                {"player": 2, "ok": True, "output": "short"},
            ],
            composite_truncated=True,
            composite_output="",
        )
        entries = {entry["client"]["player"]: entry for entry in record["entries"][1:]}
        self.assertIsNone(entries[1]["truncated"])
        self.assertEqual(
            entries[1]["truncation_evidence"], "at_or_above_bridge_entry_limit"
        )
        self.assertIsNone(entries[2]["truncated"])
        self.assertEqual(
            entries[2]["truncation_evidence"], "unattributed_composite_flag"
        )
        self.assertEqual(entries[2]["remainder"], "unknown")
        self.assertTrue(record["truncation"]["any"])
        self.assertTrue(
            any("never transmitted" in note for note in record["not_captured"])
        )

    def test_retention_is_bounded_and_pruned_cursors_are_refused(self):
        oldest = self.retain("e" * 32, [1])
        page = self.store.page(oldest, max_bytes=64, head=True)
        self.retain("f" * 32, [2])
        self.retain("0" * 32, [3])
        self.assertEqual(
            [record["request_id"] for record in self.store.records()],
            ["0" * 32, "f" * 32],
        )
        self.assertFalse((self.directory / oldest["artifact"]).exists())
        with self.assertRaises(UnretainedArtifact):
            self.store.read(page["cursor"], 64)

    def test_foreign_session_and_malformed_cursors_are_refused(self):
        record = self.retain("a" * 32, [1])
        page = self.store.page(record, max_bytes=64, head=True)
        cursor = page["cursor"]
        self.assertEqual(self.store.read(cursor, 64)[0]["run_id"], "run-a")
        with self.assertRaises(ValueError):
            self.store.read(dict(cursor, run_id="other"), 64)
        with self.assertRaises(ValueError):
            self.store.read(
                {key: cursor[key] for key in ("run_id", "inode", "offset")}, 64
            )
        with self.assertRaises(ValueError):
            self.store.read(dict(cursor, unknown=1), 64)
        with self.assertRaises(ValueError):
            self.store.read(dict(cursor, offset=-1), 64)
        with self.assertRaises(ValueError):
            self.store.read(dict(cursor, offset=True), 64)
        with self.assertRaises(ValueError):
            self.store.read(dict(cursor, artifact="../index.json"), 64)
        with self.assertRaises(UnretainedArtifact):
            self.store.read(dict(cursor, inode=cursor["inode"] + 1), 64)
        with self.assertRaises(UnretainedArtifact):
            self.store.read(dict(cursor, offset=10**9), 64)

    def test_missing_artifact_is_reported_not_served_from_elsewhere(self):
        record = self.retain("b" * 32, [1])
        page = self.store.page(record, max_bytes=64, head=True)
        (self.directory / record["artifact"]).unlink()
        with self.assertRaises(UnretainedArtifact):
            self.store.read(page["cursor"], 64)
        fresh = self.store.page(record, max_bytes=64, head=True)
        self.assertIn("unavailable", fresh)
        self.assertIsNone(fresh["cursor"])

    def test_channel_attribution_and_incremental_scan(self):
        log = self.directory.parent / "server.log"
        log.write_text("", encoding="utf-8")
        channel = self.store.refresh_channel(run_id="run-a", source=log)
        self.assertEqual(
            channel["observed"]["bridge_forwarded"]["state"], "not_scanned"
        )
        with log.open("a", encoding="utf-8") as stream:
            stream.write(error_block(5, "Eve", "boom") + "\n")
        channel = self.store.refresh_channel(run_id="run-a", source=log)
        entries = channel["entries"]
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["client"]["player"], 5)
        self.assertEqual(entries[0]["attribution_source"], "server_log_echo")
        self.assertEqual(channel["observed"]["bridge_forwarded"]["state"], "observed")
        # A second refresh does not duplicate the already retained record.
        channel = self.store.refresh_channel(run_id="run-a", source=log)
        self.assertEqual(len(channel["entries"]), 1)
        # Absence is reported as not observed, never as proof of absence.
        with log.open("a", encoding="utf-8") as stream:
            stream.write("[middleware] Heartbeat: Eve (ID: 5) age=1.0\n")
        channel = self.store.refresh_channel(run_id="run-a", source=log)
        self.assertEqual(len(channel["entries"]), 1)

    def test_channel_rotation_is_reported_and_scanned_from_the_start(self):
        log = self.directory.parent / "server.log"
        log.write_text(error_block(5, "Eve", "one") + "\n", encoding="utf-8")
        first = self.store.refresh_channel(run_id="run-a", source=log)
        log.unlink()
        # A replacement whose opening bytes and length differ from the scanned
        # window leaves no ambiguity for rotation detection on any filesystem.
        replacement = error_block(6, "Mallory", "a much longer replacement line") + "\n"
        log.write_text(replacement, encoding="utf-8")
        self.assertNotEqual(
            log.stat().st_size,
            first["scan"]["scanned_bytes"],
            "the replacement fixture must differ in length from the scanned log",
        )
        channel = self.store.refresh_channel(run_id="run-a", source=log)
        # A replaced log is a new source generation: it is rescanned from the start
        # and the entries that described the replaced bytes are not carried over, so
        # two sources are never mixed in one channel.
        self.assertEqual(channel["scan"]["rotations"], 1)
        self.assertEqual(channel["generation"], 2)
        self.assertEqual([e["client"]["player"] for e in channel["entries"]], [6])

    def test_the_writer_stores_exactly_the_bytes_it_is_given(self):
        """os.write fidelity: the artifact must hold the exact encoded bytes."""
        payload = "a" + chr(10) + "b" + chr(13) + chr(10) + "c"
        start, end = self.store._append("fidelity.log", payload)
        raw = (self.store.directory / "fidelity.log").read_bytes()
        self.assertEqual(start, 0)
        self.assertEqual(end, len(payload.encode("utf-8")))
        self.assertEqual(raw, payload.encode("utf-8"), "raw=" + repr(raw))

    def test_normalisation_strips_a_carriage_return_from_a_capture(self):
        """A CRLF capture is retained as LF by the entry boundary."""
        record = self.store.retain_probe(
            run_id="run-a",
            request_id="f" * 32,
            command="client_lua_run",
            target="all",
            clients=[
                {
                    "player": 1,
                    "ok": True,
                    "output": "alpha" + chr(13) + chr(10) + "beta",
                }
            ],
            composite_output="first" + chr(13) + chr(10),
        )
        entry = record["entries"][0]
        artifacts = sorted(self.store.directory.glob("probe-*.log"))
        raw = artifacts[0].read_bytes()
        self.assertNotIn(b"\r", raw, "raw=" + repr(raw))
        self.assertEqual(entry["retained_bytes"], len("first" + chr(10)))

    def test_a_simple_capture_retains_no_carriage_return(self):
        """Retention normalises newlines, so a page never carries a CR."""
        record = self.retain("e" * 32, [1], output="line one")
        pages, page = [], self.store.page(record, max_bytes=512, head=True)
        while True:
            pages.append(page["output"])
            if not page["has_more"]:
                break
            page = self.store.read(page["cursor"], 512)[1]
        retained = "".join(pages)
        artifacts = sorted(self.directory.glob("probe-*.log"))
        self.assertTrue(artifacts, "the probe artifact must exist")
        raw = artifacts[0].read_bytes()
        self.assertNotIn(
            "\r", retained, "retained=" + repr(retained) + " raw=" + repr(raw)
        )
        self.assertNotIn(b"\r", raw, "raw artifact=" + repr(raw))

    def test_replacement_is_detected_by_the_scan_helper_itself(self):
        """The detection rule must fire before any store-level bookkeeping."""
        log = self.directory.parent / "probe.log"
        scan = {}
        log.write_text("first scan line\n", encoding="utf-8")
        text, scan, rotated = nanos_middleware.client_output._scan_source(
            dict(scan), log
        )
        self.assertFalse(rotated)
        self.assertIn("first scan line", text)
        recorded = dict(scan)
        log.unlink()
        log.write_text("a clearly different replacement line\n", encoding="utf-8")
        text, scan, rotated = nanos_middleware.client_output._scan_source(
            dict(recorded), log
        )
        self.assertTrue(
            rotated,
            "recorded=" + repr(recorded) + " size=" + str(log.stat().st_size),
        )
        self.assertIn("replacement", text)

    def test_inaccessible_source_is_reported_and_never_scanned_as_empty(self):
        log = self.directory.parent / "server.log"
        log.write_text(error_block(5, "Eve", "one") + "\n", encoding="utf-8")
        self.store.refresh_channel(run_id="run-a", source=log)
        snapshot = self.store.channel()
        log.unlink()
        channel = self.store.refresh_channel(run_id="run-a", source=log)
        self.assertIn("inaccessible", channel["scan"])
        self.assertTrue(channel["scan"]["inaccessible"])
        self.assertEqual(
            channel["observed"]["bridge_forwarded"]["state"], "unavailable"
        )
        self.assertEqual(len(channel["entries"]), len(snapshot["entries"]))

    def test_nul_padded_source_records_are_marked_incomplete(self):
        log = self.directory.parent / "server.log"
        log.write_bytes(
            b"ClientLuaResult "
            + b"9" * 32
            + b' player=3 ok=true {"output":"v"}\x00\x00\n'
        )
        channel = self.store.refresh_channel(run_id="run-a", source=log)
        self.assertEqual(channel["scan"]["nul_removed"], 2)
        self.assertEqual(channel["entries"][0]["client"]["player"], 3)
        self.assertTrue(channel["entries"][0]["truncated"])
        self.assertEqual(
            channel["entries"][0]["truncation_evidence"], "nul_padded_record"
        )

    def test_channel_rotation_drops_old_generation_and_refuses_its_cursor(self):
        store = ClientOutputStore(self.directory, retention=2)
        log = self.directory.parent / "server.log"
        log.write_text(error_block(1, "A", "one") + "\n", encoding="utf-8")
        channel = store.refresh_channel(run_id="run-a", source=log)
        page = store.page(channel, max_bytes=64, head=True)
        with log.open("a", encoding="utf-8") as stream:
            stream.write(error_block(2, "B", "two") + "\n")
        with patch.object(nanos_middleware.client_output, "CHANNEL_BYTE_LIMIT", 1):
            rotated = store.refresh_channel(run_id="run-a", source=log)
        self.assertEqual(rotated["generation"], 2)
        self.assertEqual([e["client"]["player"] for e in rotated["entries"]], [2])
        self.assertGreaterEqual(rotated["scan"]["rotations"], 1)
        with self.assertRaises(UnretainedArtifact):
            store.read(page["cursor"], 64)

    def test_replacement_checkpoint_survives_refresh_and_append(self):
        log = self.directory.parent / "server.log"
        log.write_text(result_line("a" * 32, 1, "old") + "\n")
        self.store.refresh_channel(run_id="run-a", source=log)
        log.rename(log.with_suffix(".old"))
        log.write_text(result_line("b" * 32, 2, "replacement") + "\n")
        replaced = self.store.refresh_channel(run_id="run-a", source=log)
        page = self.store.page(replaced, max_bytes=64, head=True)
        again = self.store.refresh_channel(run_id="run-a", source=log)
        self.assertEqual(again["generation"], replaced["generation"])
        self.store.read(page["cursor"], 64)
        with log.open("a") as stream:
            stream.write(result_line("c" * 32, 3, "appended") + "\n")
        appended = self.store.refresh_channel(run_id="run-a", source=log)
        self.assertEqual(appended["generation"], replaced["generation"])
        self.assertEqual([e["client"]["player"] for e in appended["entries"]], [2, 3])

    def test_foreign_session_resets_the_channel(self):
        log = self.directory.parent / "server.log"
        log.write_text(error_block(5, "Eve", "one") + "\n", encoding="utf-8")
        first = self.store.refresh_channel(run_id="run-a", source=log)
        second = self.store.refresh_channel(run_id="run-b", source=log)
        self.assertNotEqual(first["artifact"], second["artifact"])
        self.assertFalse((self.directory / first["artifact"]).exists())
        with self.assertRaises(UnretainedArtifact):
            self.store.read(
                {
                    "run_id": "run-b",
                    "artifact": first["artifact"],
                    "inode": 1,
                    "offset": 0,
                },
                64,
            )
        # A retained artifact from the live session still refuses a foreign run.
        retained = self.store.find(second["artifact"])
        page = self.store.page(retained, max_bytes=64, head=True)
        with self.assertRaises(ValueError):
            self.store.read(dict(page["cursor"], run_id="run-a"), 64)


class RuntimeClientOutputTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.runtime = Runtime(RuntimeContext(self.root, self.root / "state"))
        self.log = self.root / "server.log"
        self.log.write_bytes(b"SUCCESS  Server started!\n")
        self.record = dict(run_id="run-current", log=str(self.log), offline=True)
        for name, value in (
            ("_record", self.record),
            ("_owned", True),
            ("process_status", "alive"),
            ("owned_clients", []),
        ):
            mocked = patch.object(self.runtime, name, return_value=value)
            mocked.start()
            self.addCleanup(mocked.stop)

    def run_client(
        self, clients, *, truncated=False, composite_output="command output"
    ):
        runtime = self.runtime
        request = {
            "id": "a" * 32,
            "command": "client_lua_run",
            "args": ["all", "return 1"],
        }
        report = {
            "id": request["id"],
            "command": "client_lua_run",
            "ok": True,
            "status": "completed",
            "output": composite_output,
            "truncated": truncated,
            "clients": clients,
        }
        with (
            patch("nanos_middleware.commands.diagnostic_request", return_value=request),
            patch.object(runtime, "execute", return_value={"offset": 4}),
            patch.object(
                runtime,
                "logs",
                return_value="COMMAND_END " + request["id"] + " " + json.dumps(report),
            ),
            patch.object(runtime, "wait", return_value={}),
        ):
            return runtime.execute_report("client_lua_run all return 1")

    def test_execute_report_marks_each_client_entry_and_exposes_a_cursor(self):
        result = self.run_client(
            [
                {"player": 7, "ok": True, "output": "small"},
                {"player": 8, "ok": True, "output": "z" * CLIENT_ENTRY_CHAR_LIMIT},
            ],
            composite_output="c" * 40000,
        )
        entries = result["report"]["clients"]
        self.assertEqual(entries[0]["truncated"], False)
        self.assertIsNone(entries[1]["truncated"])
        self.assertEqual(entries[1]["retained_bytes"], CLIENT_ENTRY_CHAR_LIMIT)
        self.assertEqual(entries[1]["remainder"], "unknown")
        document = result["client_output"]
        self.assertEqual(document["kind"], "probe")
        self.assertEqual(document["request_id"], "a" * 32)
        self.assertEqual(document["attribution"]["clients"], [7, 8])
        self.assertEqual(document["attribution"]["per_client_evidence"], True)
        self.assertTrue(document["has_more"])
        self.assertFalse(document["truncated_before"])
        self.assertTrue(document["truncation"]["any"])
        self.assertTrue(
            any("never transmitted" in note for note in document["not_captured"])
        )
        # The cursor retrieves the retained remainder, bounded page by page.
        pages = [document["output"]]
        cursor = document["cursor"]
        while True:
            page = self.runtime.read_client_output_page(cursor, max_bytes=8192)
            pages.append(page["output"])
            if not page["has_more"]:
                break
            self.assertGreater(page["cursor"]["offset"], cursor["offset"])
            cursor = page["cursor"]
        retained = "".join(pages)
        self.assertTrue(retained.startswith("c" * 100))
        self.assertIn("small", retained)
        self.assertIn("z" * CLIENT_ENTRY_CHAR_LIMIT, retained)
        # Retained bytes are normalised to LF, so the length is expressed with
        # explicit characters; a checkout's line-ending convention cannot shift it.
        expected = (
            "c" * 40000
            + chr(10)
            + "small"
            + chr(10)
            + "z" * CLIENT_ENTRY_CHAR_LIMIT
            + chr(10)
        )
        self.assertEqual(retained, expected)

    def test_probe_selection_by_exact_client_never_substitutes_another(self):
        self.run_client([{"player": 7, "ok": True, "output": "seven"}])
        page = self.runtime.client_probe_output(player=7, max_bytes=4096)
        self.assertIn("seven", page["output"])
        self.assertEqual(page["attribution"]["client"]["player"], 7)
        with self.assertRaises(MiddlewareRuntimeError):
            self.runtime.client_probe_output(player=9)

    def test_channel_reports_delayed_lines_and_continues_with_a_cursor(self):
        with self.log.open("a", encoding="utf-8") as stream:
            stream.write(error_block(4, "Dana", "delayed") + "\n")
        page = self.runtime.client_output_channel(max_bytes=4096)
        self.assertIn("delayed", page["output"])
        self.assertEqual(page["entries"][0]["client"]["player"], 4)
        continuation = self.runtime.read_client_output_page(
            page["cursor"], max_bytes=4096
        )
        self.assertFalse(continuation["has_more"])

    def test_foreign_cursor_and_bad_page_size_are_refused(self):
        self.run_client([{"player": 7, "ok": True, "output": "seven"}])
        document = self.runtime.client_probe_output(player=7, max_bytes=4096)
        with self.assertRaises(ValueError):
            self.runtime.read_client_output_page(
                dict(document["cursor"], run_id="other")
            )
        with self.assertRaises(ValueError):
            self.runtime.read_client_output_page(None)
        with self.assertRaises(ValueError):
            self.runtime.client_probe_output(max_bytes=0)
        with self.assertRaises(ValueError):
            self.runtime.client_probe_output(player=0)
        with self.assertRaises(MiddlewareRuntimeError):
            self.runtime.read_client_output_page(
                dict(document["cursor"], artifact="index.json")
            )

    def test_unowned_runtime_refuses_client_output(self):
        with patch.object(self.runtime, "_owned", return_value=False):
            with self.assertRaises(MiddlewareRuntimeError):
                self.runtime.client_output_channel()
            with self.assertRaises(MiddlewareRuntimeError):
                self.runtime.client_probe_output()

    def test_diagnostic_snapshot_carries_attributed_output_without_losing_context(self):
        with self.log.open("a", encoding="utf-8") as stream:
            stream.write("S_ERR client error\n" + error_block(4, "Dana", "boom") + "\n")
        with patch.object(self.runtime, "signals", return_value={"clients_ready": 1}):
            snapshot = self.runtime._client_diagnostic_snapshot(None)
        self.assertEqual(snapshot["readiness_health"], {"clients_ready": 1})
        self.assertIn("S_ERR client error", snapshot["recent_diagnostics"])
        self.assertEqual(snapshot["client_output"]["entries"][0]["client"]["player"], 4)
        self.assertEqual(
            snapshot["client_output"]["attribution"]["session"], "run-current"
        )

    def test_snapshot_keeps_existing_fields_when_retention_is_unavailable(self):
        runtime = object.__new__(Runtime)
        with (
            patch.object(runtime, "signals", return_value={"clients_ready": 1}),
            patch.object(runtime, "logs", return_value="S_ERR client error\n"),
        ):
            snapshot = runtime._client_diagnostic_snapshot(None)
        self.assertEqual(snapshot["recent_diagnostics"], ["S_ERR client error"])
        self.assertIn("unavailable", snapshot["client_output"])

    def test_disabled_bridge_is_not_reported_as_absence_of_output(self):
        page = self.runtime.client_output_channel(max_bytes=4096)
        self.assertEqual(page["observed"]["bridge_forwarded"]["state"], "not_observed")
        self.assertIn("not proof", page["observed"]["bridge_forwarded"]["detail"])
        self.assertEqual(
            page["observed"]["native_windows_logs"]["state"], "not_attributed"
        )

    def test_client_reply_byte_limit_is_documented_for_consumers(self):
        self.assertEqual(CLIENT_REPLY_BYTE_LIMIT, 8192)


class ClientOutputBoundTests(unittest.TestCase):
    """Published views stay bounded while the artifact keeps every retained byte."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.runtime = Runtime(RuntimeContext(self.root, self.root / "state"))

    def test_document_omits_old_entries_but_reports_how_many(self):
        record = {
            "kind": "channel",
            "run_id": "run-a",
            "entries": [
                {"origin": "evaluation_return", "client": {"player": index}}
                for index in range(70)
            ],
        }
        document = self.runtime._client_output_document(record)
        self.assertEqual(len(document["entries"]), 64)
        self.assertEqual(document["entries_omitted"], 6)
        self.assertEqual(document["entries"][0]["client"]["player"], 6)
        self.assertIn("artifact", document["entries_note"])

    def test_small_records_are_published_whole(self):
        record = {
            "kind": "probe",
            "run_id": "run-a",
            "entries": [{"origin": "evaluation_return", "client": {"player": 1}}],
        }
        document = self.runtime._client_output_document(record)
        self.assertEqual(len(document["entries"]), 1)
        self.assertNotIn("entries_omitted", document)

    def test_cursor_page_must_still_describe_the_requested_client(self):
        store = self.runtime._client_output_store()
        record = store.retain_probe(
            run_id="run-a",
            request_id="a" * 32,
            command="client_lua_run",
            target="all",
            clients=[{"player": 7, "ok": True, "output": "value"}],
        )
        with patch.object(self.runtime, "_owned_run", return_value={"run_id": "run-a"}):
            page = store.page(record, max_bytes=64, head=True)
            cursor = dict(page["cursor"], offset=0)
            with self.assertRaises(ValueError):
                self.runtime.client_probe_output(cursor=cursor, player=9)
            with self.assertRaises(ValueError):
                self.runtime.client_probe_output(cursor=cursor, request_id="b" * 32)
            allowed = self.runtime.client_probe_output(cursor=cursor, player=7)
        self.assertIn("value", allowed["output"])
        self.assertEqual(allowed["attribution"]["clients"], [7])


class ClientOutputOwnershipTests(unittest.TestCase):
    """The retained channel is served only to the recorded runtime owner."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.runtime = Runtime(RuntimeContext(self.root, self.root / "state"))
        self.log = self.root / "server.log"
        self.log.write_text(error_block(3, "Cara", "delayed") + "\n", encoding="utf-8")

    def record(self, **overrides):
        record = {
            "run_id": "run-real",
            "log": str(self.log),
            "context": str(self.runtime.context.state_dir),
            "root": str(self.root),
            "identity": {"pid": 1},
        }
        record.update(overrides)
        self.runtime.state_path.write_text(json.dumps(record), encoding="utf-8")
        return record

    def test_recorded_owner_can_read_the_channel(self):
        self.record()
        page = self.runtime.client_output_channel(max_bytes=4096)
        self.assertEqual(page["entries"][0]["client"]["player"], 3)
        self.assertEqual(page["attribution"]["session"], "run-real")
        self.assertIn("delayed", page["output"])

    def test_another_context_session_is_refused(self):
        self.record(context=str(self.root / "other-state"))
        for call in (
            self.runtime.client_output_channel,
            self.runtime.client_probe_output,
        ):
            with self.assertRaises(MiddlewareRuntimeError):
                call()
        with self.assertRaises(MiddlewareRuntimeError):
            self.runtime.read_client_output_page(
                {
                    "run_id": "run-real",
                    "artifact": "probe-a.log",
                    "inode": 1,
                    "offset": 0,
                }
            )

    def test_session_without_a_recorded_run_reports_no_owned_run(self):
        with self.assertRaises(MiddlewareRuntimeError):
            self.runtime.client_output_channel()
