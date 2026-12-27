"""Private short-lived child process. Only JSON sketches cross the process boundary."""

import json
import os
import sys
from pathlib import Path

CPU_SECONDS = 90
MEMORY = 1536 << 20


def limits():
    if os.name == "posix":
        import resource

        os.nice(12)
        resource.setrlimit(resource.RLIMIT_CPU, (CPU_SECONDS, CPU_SECONDS))
        resource.setrlimit(resource.RLIMIT_AS, (MEMORY, MEMORY))
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
        resource.setrlimit(resource.RLIMIT_FSIZE, (0, 0))
    else:
        import time
        from threading import Thread

        import psutil

        task = psutil.Process()
        task.nice(psutil.BELOW_NORMAL_PRIORITY_CLASS)

        def watch():
            while True:
                cpu = task.cpu_times()
                if task.memory_info().rss > MEMORY or cpu.user + cpu.system > CPU_SECONDS:
                    os._exit(2)
                time.sleep(0.1)

        Thread(target=watch, daemon=True).start()


def main():
    limits()
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from arena.detection.extract import MAX_MODEL, extract, members

    def local_files():
        for path in map(Path, sys.argv[1:]):
            if path.stat().st_size > MAX_MODEL:
                raise ValueError("Model budget exceeded")
            yield path.name, path.read_bytes()

    result = extract(local_files() if sys.argv[1:] else members(sys.stdin.buffer))
    if os.getenv("MEASURE_SCAN"):
        import time

        if os.name == "nt":
            import psutil

            peak = psutil.Process().memory_info().peak_wset
        else:
            import resource

            peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * 1024
        result["metrics"] = {"peak_mib": round(peak / 2**20, 2), "cpu_s": round(time.process_time(), 3)}
    json.dump(result, sys.stdout, separators=(",", ":"))


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:  # noqa: BLE001 - redact all decoder errors at the child boundary.
        # Never include participant filenames or arbitrary model bytes in logs.
        sys.exit(type(exc).__name__)
