"""Make shared native health checks available to direct script entry points."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from nanos_middleware.client_health import read_health as read_health  # noqa: E402
