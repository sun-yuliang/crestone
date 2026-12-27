"""Run exactly one bounded static reader. A participant package is only stdin."""

import json
import os
import subprocess
import sys
from pathlib import Path


def scan(*, package=None, files=(), metrics=None):
    env = {k: os.environ[k] for k in ("SYSTEMROOT", "WINDIR", "PATH", "TEMP", "TMP") if k in os.environ}
    env.update(OPENBLAS_NUM_THREADS="1", MKL_NUM_THREADS="1", OMP_NUM_THREADS="1")
    if metrics is not None:
        env["MEASURE_SCAN"] = "1"
    proc = subprocess.run(
        [sys.executable, "-I", "-B", str(Path(__file__).with_name("scan.py")), *map(str, files)],
        stdin=package if package is not None else subprocess.DEVNULL,
        capture_output=True,
        env=env,
        timeout=150,
        check=True,
    )
    if len(proc.stdout) > 2 << 20:
        raise ValueError("Profile too large")
    result = json.loads(proc.stdout)
    if metrics is not None:
        metrics.update(result.pop("metrics"))
    return result
