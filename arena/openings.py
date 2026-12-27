"""Canonical opening keys and validation for private book imports."""

from hashlib import sha256

from worker.gomoku import SIZE, opening_board

from .projects import GOMOKU

FORMAT = "crestone-openings-v1"


def opening_id(project, moves):
    """Match Cresto's canonical position key, including whole-color interchange."""

    def encode(points):
        return ";".join(f"{x},{y}" for x, y in sorted(points))

    turn = "white" if len(moves) % 2 else "black"
    variants = []
    for flip in (False, True):
        points = [(SIZE - 1 - x if flip else x, y) for x, y in moves]
        for _ in range(4):
            a, b = sorted((encode(points[::2]), encode(points[1::2])))
            variants.append(f"black={a}|white={b}|next={turn}")
            points = [(SIZE - 1 - y, x) for x, y in points]
    rule = project.removeprefix("gomoku-")
    return sha256(f"{rule}-{SIZE}|position|{min(variants)}".encode("ascii")).hexdigest()


def read_book(data):
    if not isinstance(data, dict) or data.get("format") != FORMAT:
        raise ValueError("Unsupported opening book format")
    project, rows = data.get("project"), data.get("openings")
    if project != GOMOKU:
        raise ValueError("Unsupported competition")
    if not isinstance(rows, list) or not rows:
        raise ValueError("Expected a nonempty list of openings")
    found = set()
    for index, row in enumerate(rows, 1):
        try:
            if not isinstance(row, dict) or not isinstance(row.get("moves"), list) or not row["moves"]:
                raise ValueError("Expected a move list")
            opening_board(row["moves"])
            score = row.get("black_score")
            if type(score) not in (float, int) or not 0.45 <= score <= 0.55:
                raise ValueError("Black score must be between 0.45 and 0.55")
            key = opening_id(project, row["moves"])
            if key != row.get("id"):
                raise ValueError("Opening ID does not match position and rule")
            if key in found:
                raise ValueError("Duplicate or equivalent opening")
            found.add(key)
        except ValueError as exc:
            raise ValueError(f"Opening {index}: {exc}") from exc
    return project, rows
