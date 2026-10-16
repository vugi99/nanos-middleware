"""Secret redaction shared by every bounded diagnostic excerpt.

Diagnostics quote user input (client launch logs, submitted Lua source, engine
error text). Quoting is useful only when it cannot leak credentials, so all
excerpts pass through :func:`redact_secrets` before they are returned.
"""

import re

# Only key/value shaped secrets are redacted; the diagnostic phrases themselves
# (for example "Failed to get Steam Auth Ticket") must stay readable.
SECRET_RE = re.compile(
    r"(?i)\b(token|password|passwd|secret|api[_-]?key|auth[_-]?ticket|ticket)\b"
    r"(\s*[:=]\s*)(\S+)"
)


def redact_secrets(text):
    """Remove key/value shaped credentials from diagnostic text."""
    return SECRET_RE.sub(lambda match: match.group(1) + "=" + "[redacted]", str(text))
