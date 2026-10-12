"""Native monitor availability is independent of client process liveness."""

import json
import math
import time
from pathlib import Path


def read_health(entry, *, directory=".logs", now=None):
    """Return a fresh launch-scoped snapshot or a structured unavailable result."""
    unavailable = {
        "code": "CLIENT_HEALTH_UNAVAILABLE",
        "pid": entry.get("pid"),
        "health_status": "unavailable",
    }
    try:
        health = json.loads(
            (Path(directory) / f"client_health_{entry['pid']}.json").read_text(
                encoding="utf-8"
            )
        )
    except FileNotFoundError:
        reason = "missing"
    except OSError as error:
        reason = "unreadable"
        unavailable["publication_error"] = str(error)
    except ValueError:
        reason = "malformed"
    else:
        if not isinstance(health, dict):
            reason = "malformed"
        elif health.get("pid") != entry.get("pid") or health.get(
            "spawn_time"
        ) != entry.get("spawn_time"):
            reason = "wrong_spawn"
        else:
            checked = health.get("checked_at")
            if type(checked) not in (int, float) or not math.isfinite(checked):
                reason = "malformed"
            else:
                age = (time.time() if now is None else now) - checked
                unavailable["snapshot_age_seconds"] = age
                if not 0 <= age <= 3:
                    reason = "stale"
                elif "code" in health and not isinstance(health["code"], str):
                    reason = "malformed"
                else:
                    return health
            if health.get("publication_error"):
                unavailable["publication_error"] = health["publication_error"]
    unavailable.update(
        reason=reason,
        detail=f"Native client health monitor unavailable ({reason}); process liveness is reported separately.",
    )
    return unavailable
