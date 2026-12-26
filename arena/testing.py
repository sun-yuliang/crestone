"""Offline fixtures for arena tests."""

from django.contrib.auth.models import User
from django.db import transaction

from .ladder import publish
from .models import Engine, GitHubAccount, Job, Opening, Version
from .openings import opening_id
from .projects import GOMOKU

OFFICIAL = {"cresto-hard", "cresto-medium", "cresto-easy"}


@transaction.atomic
def activate(name, project=GOMOKU, *, author=None):
    """Only the three sparring engines are ownerless in the test roster."""
    engine = Engine.objects.filter(project=project, name=name).first()
    if engine is None:
        account = None
        if name not in OFFICIAL:
            login = author or f"player-{User.objects.count() + 1}"
            user = User.objects.create_user(username=login, is_active=False)
            account = GitHubAccount.objects.create(user=user, login=login, github_id=10_000_000_000 + user.pk)
        engine = Engine.objects.create(project=project, name=name, owner=account.user if account else None)
    version = Version.objects.create(
        engine=engine, submitted_by=None if engine.is_official else engine.owner.github
    )
    version.fingerprint = f"{version.pk:064x}"
    publish(version)
    engine.refresh_from_db()
    return version


def queue_update(old):
    """Match the owner and submitter recorded by the real submission endpoints."""
    engine = old.engine
    author = None
    if engine.owner_id:
        User.objects.filter(pk=engine.owner_id).update(is_active=True)
        author = engine.owner.github
    candidate = Version.objects.create(engine=engine, submitted_by=author)
    Job.objects.create(first=candidate)
    return candidate


def sample_game(opening, result="draw"):
    """Complete the three-stone test positions with legal, timed moves."""
    if result == "draw":
        # Two rows of each checkerboard phase break both diagonals.
        cells = {(x, y): (x + y // 2) % 2 for y in range(15) for x in range(15)}
        for point in opening:
            del cells[tuple(point)]
        diff = sum(cells.values()) - len(cells) // 2
        if diff:
            cells[(14 if diff > 0 else 13, 14)] = int(diff < 0)
        black, white = ([p for p, c in cells.items() if c == i] for i in range(2))
    else:
        white = [(x, 14) for x in range(4)]
        black = [(x, 12) for x in range(5)]
        white.append((4 if result == "white" else 9, 14))
    moves = [[*p, 1] for pair in zip(white, black, strict=True) for p in pair]
    if result == "white":
        moves.pop()
    return {
        "result": result,
        "reason": "full" if result == "draw" else "five",
        "black_ms": len(moves) // 2,
        "white_ms": (len(moves) + 1) // 2,
        "moves": moves,
        "started_ms": 1000,
        "ended_ms": 1000 + len(moves),
    }


def position(index):
    moves = [[0, 0], [1, 0], [1 + index % 12, 1 + index // 12]]
    return {"id": opening_id(GOMOKU, moves), "moves": moves, "black_score": 0.5}


def seed_book(count):
    Opening.objects.bulk_create([Opening(project=GOMOKU, **position(i)) for i in range(count)])


def validation(job, status="passed"):
    return {"status": status, "fingerprint": f"{job.first_id:064x}"}
