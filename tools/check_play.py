"""Run in a fresh, delegated Linux service. Inputs are staged Linux engine directories."""

import argparse
import json
import os
from pathlib import Path

from worker.gomoku import SIZE, Fault, move, place
from worker.practice import pool_group
from worker.sandbox import groups, sandbox


def measure(package, parent, mib, white, turns):
    order = sorted(
        ((x, y) for x in range(SIZE) for y in range(SIZE)),
        key=lambda p: (abs(p[0] - 7) + abs(p[1] - 7), p[0]),
    )
    board = {(7, 7): 0} if white else {}
    samples = []
    result = {"engine": package.name, "MiB": mib, "stage": "TURN" if white else "BEGIN", "ms": samples}
    with sandbox(package, parent, memory=mib << 20) as brain:
        try:
            for i in range(turns):
                point = move(brain, board, int(white), i == 0, {}, practice_memory=mib << 20)
                won = place(board, point, int(white))
                samples.append(brain.ms)
                if won or len(board) == SIZE * SIZE:
                    break
                if place(board, next(p for p in order if p not in board), int(not white)):
                    break
            result["status"] = "passed"
        except Fault as exc:
            result["status"] = str(exc)
        result["peak_MiB"] = round(int((brain.group / "memory.peak").read_text()) / (1 << 20), 1)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("packages", nargs="+", type=Path)
    parser.add_argument("--cpu", type=int, default=7)
    parser.add_argument("--turns", type=int, default=5)
    args = parser.parse_args()
    if not 1 <= args.turns <= SIZE * SIZE // 2 or args.cpu not in os.sched_getaffinity(0):
        parser.error("Invalid number of turns or CPU")
    os.sched_setaffinity(0, {args.cpu})
    parent = pool_group(groups(), args.cpu)
    for package in args.packages:
        for mib in (64, 128):
            for white in (False, True):
                sample = measure(package.resolve(strict=True), parent, mib, white, args.turns)
                print(json.dumps(sample, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
