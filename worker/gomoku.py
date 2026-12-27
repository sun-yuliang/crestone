import re
import time

SIZE = 15
LIMIT = 60000
PLAY_MS = 1000
PLAY_LEFT = 24 * 60 * 60 * 1000
PLAY_MEMORY = 128 << 20
PLAY_CAPACITY = 10
PLAY_POOL = PLAY_CAPACITY * PLAY_MEMORY
PLAY_PASSED = {"BEGIN": "passed", "TURN": "passed"}
PLAY_FAULTS = {"timeout", "illegal", "crash", "protocol", "memory"}
# J2, K3, K2 from the first balanced ladder book. White plays next.
SAMPLE_OPENING = ((9, 13), (10, 12), (10, 13))


class Fault(Exception):
    """An engine violation, distinct from a failure of the match service."""


def place(board, move, color):
    x, y = move
    if not (0 <= x < SIZE and 0 <= y < SIZE) or move in board:
        raise Fault("illegal")
    board[move] = color
    for dx, dy in ((1, 0), (0, 1), (1, 1), (1, -1)):
        line = 1
        for direction in (-1, 1):
            i, j = x, y
            while True:
                i += dx * direction
                j += dy * direction
                if board.get((i, j)) != color:
                    break
                line += 1
        if line >= 5:
            return True
    return False


def board_command(board, color):
    stones = [f"{x},{y},{1 if c == color else 2}" for (x, y), c in board.items()]
    return "\n".join(["BOARD", *stones, "DONE"])


def move(brain, board, color, first, report=None, *, practice_memory=None):
    if practice_memory:
        # START and the first search share a single turn. Never bill a queue wait.
        brain.used = 0
        brain.limit = PLAY_MS
    if first:
        if brain.ask(f"START {SIZE}") != "OK":
            raise Fault("protocol")
        commands = [
            f"INFO timeout_turn {PLAY_MS if practice_memory else LIMIT}",
            f"INFO timeout_match {PLAY_LEFT if practice_memory else LIMIT}",
            "INFO game_type 1",
            "INFO rule 0",
            f"INFO max_memory {practice_memory or 1 << 30}",
        ]
    else:
        commands = []
    commands.append(f"INFO time_left {PLAY_LEFT if practice_memory else max(0, LIMIT - brain.ms)}")
    if not board:
        commands.append("BEGIN")
    elif first and len(board) > 1:
        commands.append(board_command(board, color))
    else:
        x, y = next(reversed(board))
        commands.append(f"TURN {x},{y}")
    reply = brain.ask("\n".join(commands), report=report)
    match = re.fullmatch(r"([0-9]{1,3}),([0-9]{1,3})", reply)
    if not match:
        raise Fault("protocol")
    return tuple(map(int, match.groups()))


def validate(brain, white, opening=None, *, practice_memory=None):
    board = opening_board(opening) if opening else ({(7, 7): 0} if white else {})
    place(board, move(brain, board, int(white), True, practice_memory=practice_memory), int(white))


def opening_board(opening):
    if not 1 <= len(opening) < SIZE * SIZE:
        raise ValueError("Invalid opening length")
    board = {}
    for n, point in enumerate(opening):
        if not isinstance(point, (list, tuple)) or len(point) != 2 or any(type(v) is not int for v in point):
            raise ValueError("Invalid coordinates")
        try:
            if place(board, tuple(point), n % 2):
                raise ValueError("Opening ends the game")
        except Fault as exc:
            raise ValueError("Illegal opening move") from exc
    return board


def play(black, white, opening):
    board = opening_board(opening)
    started = time.time_ns() // 1_000_000
    moves = []
    reports = {}
    players = [black, white]
    colors = ["black", "white"]
    result, reason = "draw", "full"
    for n in range(len(opening), SIZE * SIZE):
        turn = n % 2
        before = players[turn].ms
        try:
            report = {}
            point = move(players[turn], board, turn, n < len(opening) + 2, report)
            won = place(board, point, turn)
            if report:
                reports[str(n + 1)] = report
            # Difference cumulative clocks to preserve exact sums after rounding.
            moves.append([*point, players[turn].ms - before])
            if won:
                result, reason = colors[turn], "five"
                break
        except Fault as e:
            result, reason = colors[1 - turn], str(e)
            break
    return {
        "result": result,
        "reason": reason,
        "black_ms": black.ms,
        "white_ms": white.ms,
        "moves": moves,
        **({"reports": reports} if reports else {}),
        "started_ms": started,
        "ended_ms": time.time_ns() // 1_000_000,
    }
