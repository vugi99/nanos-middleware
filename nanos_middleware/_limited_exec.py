"""Enter the new server-only cgroup before the engine can allocate memory."""

import json
import os
import sys
from pathlib import Path

launch = json.loads(Path(sys.argv[1]).read_text())
(Path(sys.argv[2]) / "cgroup.procs").write_text(str(os.getpid()))
os.execvpe(launch["args"][0], launch["args"], os.environ)
