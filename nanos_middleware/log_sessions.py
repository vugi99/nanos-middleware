"""Framework-independent extraction of marked sessions from log snapshots."""

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class SessionMarkers:
    """Patterns must capture a session identifier in a named ``id`` group."""

    start: str
    finish: str

    def compile(self):
        try:
            patterns = re.compile(self.start), re.compile(self.finish)
        except (re.error, TypeError) as exc:
            raise ValueError(f"Invalid session marker pattern: {exc}") from exc
        if any("id" not in pattern.groupindex for pattern in patterns):
            raise ValueError(
                "Session marker patterns require a named (?P<id>...) group"
            )
        return patterns


MARKER_FORMATS = {
    "generic": SessionMarkers(
        r"\bSESSION_START\s+id=(?P<id>\S+)",
        r"\bSESSION_FINISH\s+id=(?P<id>\S+)",
    ),
    "collider": SessionMarkers(
        r"\bPTEST_SESSION_START\s+id=(?P<id>\S+)",
        r"\bPTEST_SESSION_FINISH\s+id=(?P<id>\S+)",
    ),
}


@dataclass(frozen=True)
class SessionCapture:
    session_id: str
    status: str
    lines: tuple[str, ...] = ()


def extract_session(lines, session_id, markers=MARKER_FORMATS["generic"]):
    """Extract one root block; omit nested/unrelated marked blocks.

    Inspect the whole snapshot for duplicate starts before returning any data.
    A matching finish proves only that both boundaries exist in this source.
    """
    if not session_id or any(char.isspace() for char in session_id):
        raise ValueError("Session ID must be nonempty and contain no whitespace")
    start, finish = markers.compile()
    lines = list(lines)
    starts = []
    for index, line in enumerate(lines):
        match = start.search(line)
        if match and match["id"] == session_id:
            starts.append(index)
    if not starts:
        return SessionCapture(session_id, "not_found")
    if len(starts) != 1:
        return SessionCapture(session_id, "ambiguous")
    output = [lines[starts[0]]]
    nested = []
    for line in lines[starts[0] + 1 :]:
        opening, closing = start.search(line), finish.search(line)
        if opening:
            nested.append(opening["id"])
            continue
        if closing:
            identifier = closing["id"]
            if identifier == session_id:
                output.append(line)
                return SessionCapture(session_id, "complete", tuple(output))
            if identifier in nested:
                # An outer finish also closes any unfinished child blocks.
                del nested[nested.index(identifier) :]
            continue
        if not nested:
            output.append(line)
    return SessionCapture(session_id, "incomplete", tuple(output))
