"""Tiny reproducible CPU test. Optional delay allows exercising checkpoint recovery."""

import json
import os
import platform
import sys
import time
from pathlib import Path

output = Path(os.environ["COLAB_OUTPUT_DIR"])
checkpoint = Path(os.environ["COLAB_CHECKPOINT_DIR"]) / "step.json"
state = json.loads(checkpoint.read_text()) if checkpoint.exists() else {"step": 0, "total": 0}
start = state["step"]
duration = int(sys.argv[1]) if len(sys.argv) > 1 else 0
for i in range(start, 10):
    state.update(step=i + 1, total=state["total"] + sum(x * x for x in range(i * 100, i * 100 + 100)))
    tmp = checkpoint.with_suffix(".tmp")
    tmp.write_text(json.dumps(state))
    tmp.replace(checkpoint)
    print("step", i + 1, "total", state["total"], flush=True)
    time.sleep(duration / 10)
assert state["total"] == 332833500
result = dict(
    state,
    resumed_from=start,
    os=platform.system(),
    cpu=platform.machine(),
    python=platform.python_version(),
    run_id=os.environ["COLAB_RUN_ID"],
)
(output / "summary.json").write_text(json.dumps(result, indent=2) + "\n")
