"""Session extraction does not depend on any in-game test framework."""

import unittest

from nanos_middleware.log_sessions import (
    MARKER_FORMATS,
    SessionMarkers,
    extract_session,
)


class SessionExtractionTests(unittest.TestCase):
    def capture(self, text, identifier="root", markers=MARKER_FORMATS["generic"]):
        return extract_session(text.splitlines(keepends=True), identifier, markers)

    def test_adjacent_sessions_preserve_selected_lines(self):
        block = "prefix SESSION_START id=root\r\n  evidence\r\nSESSION_FINISH id=root outcome=failed\r\n"
        text = "SESSION_START id=before\nold\nSESSION_FINISH id=before\n" + block
        text += "SESSION_START id=after\nnew\nSESSION_FINISH id=after\n"
        result = self.capture(text)
        self.assertEqual(result.status, "complete")
        self.assertEqual("".join(result.lines), block)

    def test_nested_and_unrelated_markers_do_not_finish_or_contaminate_root(self):
        result = self.capture(
            "SESSION_START id=root\nroot evidence\nSESSION_FINISH id=root-extra\n"
            "SESSION_START id=child\nchild output\nSESSION_FINISH id=child\n"
            "more root evidence\nSESSION_FINISH id=root\nafter\n"
        )
        self.assertEqual(result.status, "complete")
        self.assertEqual(
            "".join(result.lines),
            "SESSION_START id=root\nroot evidence\nmore root evidence\nSESSION_FINISH id=root\n",
        )

    def test_missing_duplicate_and_partial_states(self):
        for text, status in (
            ("unrelated tail\nSESSION_START id=root-extra\n", "not_found"),
            (
                "SESSION_START id=root\na\nSESSION_FINISH id=root\nSESSION_START id=root\n",
                "ambiguous",
            ),
            ("SESSION_START id=root\nstill running\n", "incomplete"),
        ):
            with self.subTest(status=status):
                result = self.capture(text)
                self.assertEqual(result.status, status)
                if status != "incomplete":
                    self.assertFalse(result.lines)

    def test_custom_framework_and_optional_collider_adapter(self):
        custom = SessionMarkers(r"BEGIN\[(?P<id>[^\]]+)\]", r"END\[(?P<id>[^\]]+)\]")
        result = self.capture("BEGIN[root]\npayload\nEND[root]\n", markers=custom)
        self.assertEqual(result.status, "complete")
        collider = "[collider] PTEST_SESSION_START id=root selector=x\n[collider] PTEST_SESSION_FINISH id=root selector=x outcome=complete\n"
        self.assertEqual(self.capture(collider).status, "not_found")
        self.assertEqual(
            self.capture(collider, markers=MARKER_FORMATS["collider"]).status,
            "complete",
        )

    def test_invalid_markers_and_ids(self):
        for markers in (SessionMarkers("[", "end"), SessionMarkers("begin", "end")):
            with self.assertRaises(ValueError):
                self.capture("", markers=markers)
        for identifier in ("", "has space", "\n"):
            with self.assertRaises(ValueError):
                self.capture("", identifier)
