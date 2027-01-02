import re
from datetime import UTC, datetime, timedelta
from random import choice
from uuid import uuid4

from django.conf import settings
from django.contrib.auth.models import User
from django.db import connection, transaction
from django.db.models import Count, Exists, F, OuterRef, Q, Sum
from django.utils import timezone

from worker.gomoku import LIMIT, SIZE, Fault, opening_board, place

from .matching import choose_pair, estimate, forecasts
from .messages import checked_practice, validated_reports
from .models import (
    RESULT_FIELDS,
    Engine,
    Game,
    Job,
    Opening,
    RatingPoint,
    SubmissionDevice,
    Version,
)
from .projects import GOMOKU, lock_competition
from .ratings import BASE, add_score, fit_ratings
from .similarity import schedule_comparisons

FAILURES = {"archive", "entry", "protocol", "timeout", "crash", "illegal"}
LEASE = timedelta(minutes=10)


def locked_engines(project):
    lock_competition(project)
    return Engine.objects.select_for_update().filter(project=project, active__isnull=False).order_by("id")


def schedule(project, engines, *, slot=None):
    openings = list(Opening.objects.filter(project=project, active=True).values_list("pk", flat=True))
    if not openings or len(engines) < 2:
        return
    ratings = {e.active_id: e.rating for e in engines}
    priors = {e.active_id: e.match_prior for e in engines}
    placements = {e.active_id: (e.match_seed, e.wins - e.losses) for e in engines if e.match_seed is not None}
    matches = Job.objects.filter(first_id__in=ratings, second_id__in=ratings, opening__isnull=False)
    # Old book positions still count as evidence. Only current ones consume capacity.
    usage = matches.values_list("first_id", "second_id").annotate(
        done=Count("finished"),
        running=Count("pk", filter=Q(finished=None)),
        reserved=Count("pk", filter=Q(opening_id__in=openings)),
    )
    played, pending, full = {}, {}, set()
    for a, b, done, running, reserved in usage:
        if done:
            played[a, b] = done
        if running:
            pending[a, b] = running
        if reserved >= len(openings):
            full.add((a, b))
    pair = choose_pair(ratings, priors, played, pending, full, placements)
    if pair is None:
        return
    a, b = pair
    used = set(matches.filter(first_id=a, second_id=b).values_list("opening_id", flat=True))
    key = choice([k for k in openings if k not in used])
    return Job.objects.create(first_id=a, second_id=b, opening_id=key, slot=slot)


@transaction.atomic
def claim(slot, *, resume=False, project=GOMOKU):
    # Finish reserved pairs during maintenance, without starting new pairs
    # or assigning validations that could supersede an engine mid-drain.
    draining = settings.QUEUE_DRAIN_FILE.is_file()
    if draining and not slot:
        return
    # Protect empty slots too. This short lock covers only queue selection,
    # never game execution, downloads or results. SQLite uses BEGIN IMMEDIATE.
    if connection.vendor == "postgresql":
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_xact_lock(hashtext('arena.claim'), %s)", [slot])
    # Publication, claims and game results lock engines in ID order before
    # match jobs. Validation jobs never participate in match cancellation.
    engines = list(locked_engines(project)) if slot else []
    waiting = Job.objects.filter(finished=None, second__isnull=slot == 0)
    if slot:
        active = {e.active_id for e in engines}
        # Also clean up assignments left by workers from before this policy.
        stale = waiting.filter(first__engine__project=project).exclude(first_id__in=active, second_id__in=active)
        retire(stale)
    job = (
        waiting.select_for_update(of=("self",))
        .filter(slot=slot)
        .annotate(project_key=F("first__engine__project"))
        .first()
    )
    now = timezone.now()
    if job:
        if job.project_key != project:
            return
        if job.lease and job.expires and job.expires > now and not resume:
            return
    else:
        waiting = waiting.filter(first__engine__project=project)
        # An interrupted pair may still finish on a retired opening.
        job = (
            waiting.select_for_update(skip_locked=True, of=("self",))
            .filter(Q(expires=None) | Q(expires__lte=now))
            .annotate(started=Exists(Game.objects.filter(job_id=OuterRef("pk"))))
            .order_by("-started", "pk")
            .first()
        )
        if not job and slot and not draining:
            job = schedule(project, engines)
    if not job:
        return
    job.slot, job.lease, job.expires = slot, uuid4(), timezone.now() + LEASE
    job.save(update_fields=["slot", "lease", "expires"])
    return job


def validate_record(game, opening):
    """Replay each legal turn before storing a self-contained immutable snapshot."""
    if not isinstance(game, dict) or set(game) != {
        "result",
        "reason",
        "black_ms",
        "white_ms",
        "moves",
        "started_ms",
        "ended_ms",
    }:
        return
    result, reason, moves = game["result"], game["reason"], game["moves"]
    start, end = game["started_ms"], game["ended_ms"]
    if type(start) is not int or type(end) is not int or not 0 < start <= end < 253402300800000:
        return
    totals = [game["black_ms"], game["white_ms"]]
    if not all(type(ms) is int and 0 <= ms <= LIMIT for ms in totals):
        return
    if not isinstance(moves, list) or len(opening) + len(moves) > SIZE * SIZE:
        return
    board = opening_board(opening)
    won = False
    for turn in moves:
        if won or not isinstance(turn, list) or len(turn) != 3 or any(type(v) is not int for v in turn):
            return
        x, y, ms = turn
        color = len(board) % 2
        if not 0 <= ms <= totals[color]:
            return
        totals[color] -= ms
        try:
            won = place(board, (x, y), color)
        except Fault:
            return

    next_color = len(board) % 2
    if won:
        if reason != "five" or any(totals):
            return
    elif len(board) == SIZE * SIZE:
        if reason != "full" or any(totals):
            return
    else:
        # The unsuccessful request consumes clock time but never places a stone.
        if reason not in ("crash", "timeout", "illegal", "protocol") or totals[1 - next_color]:
            return
        if reason == "timeout" and game[("black_ms", "white_ms")[next_color]] != LIMIT:
            return
    expected = "draw" if reason == "full" else ("white", "black")[next_color]
    if result != expected:
        return
    return {
        "schema": 1,
        "rule": "freestyle",
        "size": SIZE,
        "limit_ms": LIMIT,
        "opening": opening,
        "moves": moves,
        "fault_ms": sum(totals),
        "started_ms": start,
        "ended_ms": end,
    }


def prediction_state(engine):
    return engine.rating, engine.match_prior, engine.games, engine.match_seed, engine.wins - engine.losses


def update_ratings(engines, *, completed=()):
    """Rebuild all standings from one result set under the project's engine locks."""
    active = {e.active_id: e for e in engines if e.active_id}
    fields = ("match_prior", *RESULT_FIELDS)

    def snapshot(engine):
        return tuple(getattr(engine, name) for name in fields)

    previous = {v: snapshot(e) for v, e in active.items()}
    if completed:
        # Only a newly settled color swap advances the two rolling forecasts.
        pair_scores = {}
        for game in completed:
            add_score(pair_scores, game.black_id, game.white_id, game.result)
        ((a, b),) = pair_scores
        left, right = active[a], active[b]
        points = pair_scores[a, b][0]
        left.match_prior, right.match_prior = forecasts(prediction_state(left), prediction_state(right), points)
    for engine in active.values():
        for name in RESULT_FIELDS:
            setattr(engine, name, 0)
    timed = Q(black_moves__isnull=False)
    results = (
        Game.objects.filter(
            job__finished__isnull=False, job__opening__isnull=False, black_id__in=active, white_id__in=active
        )
        .order_by()
        .values_list("black_id", "white_id", "result")
        .annotate(
            n=Count("pk"),
            b_ms=Sum("black_ms", filter=timed),
            b_moves=Sum("black_moves"),
            w_ms=Sum("white_ms", filter=timed),
            w_moves=Sum("white_moves"),
        )
    )
    scores = {}
    for black, white, result, n, b_ms, b_moves, w_ms, w_moves in results:
        active[black].add_result("black", result, b_ms, b_moves, n)
        active[white].add_result("white", result, w_ms, w_moves, n)
        add_score(scores, black, white, result, n)
    fitted = fit_ratings(scores)
    changed, ratings_only = [], []
    for version, engine in active.items():
        old_rating = engine.rating
        engine.rating = fitted.get(version, BASE)
        if snapshot(engine) != previous[version]:
            changed.append(engine)
        elif engine.rating != old_rating:
            ratings_only.append(engine)
    # Most opponents move on the ladder without playing. Avoid generating
    # CASE clauses for six unchanged fields per opponent under the project lock.
    if changed:
        Engine.objects.bulk_update(changed, ("rating", *fields))
    if ratings_only:
        Engine.objects.bulk_update(ratings_only, ["rating"])


def record_history(job, games):
    # Read counters only after acquiring the project's engine locks.
    versions = {job.first_id: job.first, job.second_id: job.second}
    for game in games:
        versions[game.black_id].add_result("black", game.result, game.black_ms, game.black_moves)
        versions[game.white_id].add_result("white", game.result, game.white_ms, game.white_moves)
    for version in versions.values():
        version.save(update_fields=RESULT_FIELDS)
    return versions


def retire(jobs):
    """Drop unplayed assignments. Preserve only legs already accepted by the referee."""
    slot = None
    for job in jobs.select_for_update(of=("self",)).order_by("pk"):
        slot = slot or job.slot
        completed = list(job.game_set.defer("record"))
        if not completed:
            job.delete()
            continue
        record_history(job, completed)
        job.finished = timezone.now()
        job.lease = job.expires = None
        job.save(update_fields=["finished", "lease", "expires"])
    return slot


def publish(candidate):
    lock_competition(candidate.engine.project)
    engines = list(Engine.objects.select_for_update().filter(project=candidate.engine.project).order_by("id"))
    engine = next(e for e in engines if e.pk == candidate.engine_id)
    # Recheck under the publication locks, including simultaneous submissions
    # by other owners. No similarity work runs in this transaction.
    if Version.objects.filter(
        engine__project=engine.project, status="passed", fingerprint=candidate.fingerprint
    ).exists():
        candidate.status = "duplicate"
        candidate.save(update_fields=["fingerprint", "status"])
        return
    candidate.status = "passed"
    old = engine.active_id
    slot = None
    if old:
        outdated = Job.objects.filter(finished=None, second__isnull=False).filter(
            Q(first_id=old) | Q(second_id=old)
        )
        slot = retire(outdated)
        # Retirement can add a lone accepted leg to history, but never rates it.
        # Other pairs may also have changed this Elo since our last match.
        RatingPoint.objects.update_or_create(
            version_id=old,
            games=engine.active.games,
            defaults={"rating": engine.rating, "reconstructed": False},
        )
    if not engine.is_official:
        number = engine.versions.filter(status="passed").count() + 1
        candidate.label = f"v{number}"
    candidate.save(update_fields=["status", "label", "fingerprint", "play_check"])
    engine.match_prior = estimate(*prediction_state(engine)) if engine.active_id else None
    engine.match_seed = engine.match_prior
    engine.active = candidate
    engine.save(update_fields=["active", "match_prior", "match_seed"])
    update_ratings(engines)
    if slot and not settings.QUEUE_DRAIN_FILE.is_file():
        # Reserve the first vacated slot now. Other slots may claim it too
        # until a worker obtains a lease, including after a worker restart.
        schedule(engine.project, [e for e in engines if e.active_id], slot=slot)
    schedule_comparisons(engine.project)
    return old or 0


def may_publish(candidate):
    owner = candidate.engine.owner_id
    if not owner:
        return not candidate.device_id and not candidate.submitted_by_id
    # Use the same account -> device -> engine lock order as submission.
    if not candidate.submitted_by_id or candidate.submitted_by.user_id != owner:
        return False
    if not User.objects.select_for_update().filter(pk=owner, is_active=True).exists():
        return False
    if not candidate.device_id:
        return True
    return (
        SubmissionDevice.objects.select_for_update()
        .filter(
            pk=candidate.device_id,
            user_id=owner,
            project=candidate.engine.project,
            approved_at__isnull=False,
            revoked=False,
        )
        .exists()
    )


@transaction.atomic
def settle(pk, lease, data, *, activated=None):
    info = Job.objects.filter(pk=pk).values_list("second_id", "first__engine__project").first()
    if not info or not lease:
        return 409
    second, project = info
    engines = list(locked_engines(project)) if second else []
    job = Job.objects.select_for_update().filter(pk=pk).first()
    if not job:
        return 409
    now = timezone.now()
    if job.finished or not job.lease or str(job.lease) != lease or not job.expires or job.expires <= now:
        return 409
    if job.second_id is None:
        candidate = job.first
        status = data.get("status")
        if not isinstance(status, str) or status not in FAILURES | {"passed"}:
            return 400
        if candidate.status != "pending":
            return 409
        candidate.stage = data.get("stage", "")
        if candidate.stage not in ("", "BEGIN", "TURN", "BOARD"):
            return 400
        if status == "passed":
            candidate.fingerprint = data.get("fingerprint")
            if (
                candidate.stage
                or not isinstance(candidate.fingerprint, str)
                or not re.fullmatch("[0-9a-f]{64}", candidate.fingerprint)
            ):
                return 400
            if not may_publish(candidate):
                status = "revoked"
        if status == "passed":
            candidate.play_check = checked_practice(data.get("play_check"))
            retired = publish(candidate)
            if activated is not None and retired is not None:
                activated(retired)
        else:
            candidate.status = status
            candidate.save(update_fields=["status", "stage"])
        job.finished = now
    else:
        if not {job.first_id, job.second_id} <= {e.active_id for e in engines}:
            return 409
        game, black = data.get("game"), data.get("black")
        record = validate_record(game, job.opening.moves)
        if record is None or type(black) is not int:
            return 400
        if reports := validated_reports(data.get("reports"), record):
            record["reports"] = reports
        previous = job.game_set.defer("record").first()
        if black != (previous.white_id if previous else job.first_id):
            return 409
        white = job.first_id if black == job.second_id else job.second_id
        current = Game.objects.create(
            job=job,
            black_id=black,
            white_id=white,
            record=record,
            result=game["result"],
            ended_at=datetime.fromtimestamp(record["ended_ms"] / 1000, UTC),
            reason=game["reason"],
            black_ms=game["black_ms"],
            white_ms=game["white_ms"],
        )
        if previous:
            job.finished = now
    # Consume the credential, but reserve the return leg for this slot even
    # between commit and refill. Only expiry lets another slot take over.
    job.lease = None
    job.expires = None if job.finished else now + LEASE
    job.save(update_fields=["finished", "lease", "expires"])
    if second and job.finished:
        played = record_history(job, [previous, current])
        update_ratings(engines, completed=(previous, current))
        RatingPoint.objects.bulk_create(
            [
                RatingPoint(version_id=e.active_id, games=played[e.active_id].games, rating=e.rating)
                for e in engines
                if e.active_id in played
            ]
        )
    return 200
