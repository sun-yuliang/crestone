"""Engine-bound practice seats and a separate FIFO queue for CPU turns."""

import hashlib
import json
from contextlib import closing, contextmanager
from datetime import timedelta
from threading import BoundedSemaphore
from uuid import UUID, uuid4

from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.db import connection, transaction
from django.db.models import F, Q
from django.http import HttpResponse, JsonResponse
from django.shortcuts import render
from django.utils import timezone
from django.utils.crypto import salted_hmac
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST

from worker.gomoku import PLAY_CAPACITY, PLAY_FAULTS, PLAY_MS, PLAY_PASSED, SIZE, Fault, opening_board, place

from . import audit
from .api import package_response, worker_only
from .messages import checked_practice, play_report, public_reports
from .models import PlayGame, PlayHost, Version
from .projects import GOMOKU, public_id, selected_project
from .results import ranked_engines, roster
from .views import english

DISCONNECT = timedelta(seconds=35)
BACKGROUND = timedelta(seconds=95)
IDLE = timedelta(minutes=5)
SEATED = ("human", "queued", "loading", "thinking", "finished")
OFFLINE = timedelta(seconds=12)
RETAIN = timedelta(minutes=10)
PREPARE = timedelta(seconds=60)
_browser_wait = BoundedSemaphore(1)


def active_versions():
    return Version.objects.filter(engine__active_id=F("pk"), engine__project=GOMOKU, status="passed")


def live():
    return PlayGame.objects.exclude(state="done")


def seated():
    return PlayGame.objects.filter(state__in=SEATED)


def waiting():
    return PlayGame.objects.filter(state="waiting")


def lock_host():
    # SQLite uses BEGIN IMMEDIATE. PostgreSQL serializes admissions, moves and
    # dispatch on this one row. No network I/O runs under the lock.
    return PlayHost.objects.select_for_update().get_or_create(pk=1)[0]


def online(host, now):
    return host.heartbeat and now - host.heartbeat < OFFLINE and not settings.QUEUE_DRAIN_FILE.is_file()


def end_games(games, reason, now):
    games.update(state="done", reason=reason, changed=now, ticket=None, wait_number=None, live={})


def expired_reason(game, now):
    if game.version.engine.active_id != game.version_id or not game.version.playable:
        return "retired"
    if now - game.seen >= (RETAIN if game.state == "paused" else BACKGROUND if game.hidden else DISCONNECT):
        return "disconnected"
    age = now - game.changed
    if (game.state == "loading" and age >= PREPARE) or (game.state == "thinking" and age >= OFFLINE):
        return "unavailable"
    return ""


def expire(host, now):
    PlayGame.objects.filter(state="done", changed__lt=now - RETAIN).delete()
    if not online(host, now):
        end_games(live(), "offline", now)
        host.checking_id = None
        return
    # Waiting and paused browsers hold no engine. Only load at most ten seated rows.
    end_games(
        waiting().filter(Q(hidden=False, seen__lte=now - DISCONNECT) | Q(hidden=True, seen__lte=now - BACKGROUND)),
        "disconnected",
        now,
    )
    end_games(
        PlayGame.objects.filter(state__in=("waiting", "paused")).exclude(
            version_id__in=active_versions().values("pk")
        ),
        "retired",
        now,
    )
    end_games(PlayGame.objects.filter(state="paused", seen__lt=now - RETAIN), "disconnected", now)
    for game in (
        seated()
        .select_related("version__engine")
        .only(
            "seen",
            "hidden",
            "changed",
            "state",
            "version__engine__active_id",
            "version__status",
            "version__play_check",
        )
    ):
        if reason := expired_reason(game, now):
            end_games(PlayGame.objects.filter(pk=game.pk), reason, now)


def notifications_available():
    return connection.vendor == "postgresql" and connection.get_autocommit()


@contextmanager
def listening(*, worker):
    # Subscribe before the queue read. Never hold a row lock during a wait.
    # UNLISTEN is essential because the next request can reuse this session.
    with connection.cursor() as cursor:
        cursor.execute("LISTEN arena_practice" if worker else "LISTEN arena_reply")
        try:
            yield
        finally:
            cursor.execute("UNLISTEN arena_practice" if worker else "UNLISTEN arena_reply")


def notified(seconds):
    with closing(connection.connection.notifies(timeout=seconds)) as notices:
        return next(notices, None) is not None


def wake_worker():
    # PostgreSQL delivers this hint only on commit. The durable FIFO is authoritative.
    if connection.vendor == "postgresql":
        with connection.cursor() as cursor:
            cursor.execute("NOTIFY arena_practice")


def wake_player():
    if connection.vendor == "postgresql":
        with connection.cursor() as cursor:
            cursor.execute("NOTIFY arena_reply")


def enqueue(game, host, now):
    host.serial += 1
    host.save(update_fields=["serial"])
    game.ticket = host.serial
    game.changed = now
    game.state = "queued"
    wake_worker()


def admit(game, host, now):
    game.wait_number = None
    game.changed = game.last_play = now
    game.state = "human"
    if not game.editing and len(game.moves) % 2 != game.human:
        enqueue(game, host, now)


def make_room(demand, now):
    """Called under the host lock only for real seat requests. Idle is not an expiry."""
    if not demand:
        return 0
    free = max(0, PLAY_CAPACITY - seated().count())
    if free >= demand:
        return demand
    # Only ten seats: ordering by the last human move gives the exact priority
    # without a second timer, mutable scores or a process-local heap.
    idle = PlayGame.objects.filter(state__in=("human", "finished"), last_play__lte=now - IDLE)
    victims = list(idle.order_by("last_play", "pk").values_list("pk", flat=True)[: demand - free])
    if victims:
        PlayGame.objects.filter(pk__in=victims).update(state="paused", changed=now)
    return free + len(victims)


def promote(host, now):
    # Always serve the oldest waiters before considering a new arrival.
    queue = list(waiting().order_by("wait_number")[:PLAY_CAPACITY])
    for game in queue[: make_room(len(queue), now)]:
        admit(game, host, now)
        game.save()


def request_seat(game, host, now):
    # Complete any cancellation or voluntary departure before considering eviction.
    promote(host, now)
    if make_room(1, now):
        admit(game, host, now)
    else:
        host.seat_serial += 1
        host.save(update_fields=["seat_serial"])
        game.wait_number = host.seat_serial
        game.state = "waiting"
        game.ticket = None
        game.changed = now


def place_stone(game, point, ms, now):
    if not isinstance(point, list) or len(point) != 2 or any(type(v) is not int for v in point):
        raise Fault("illegal")
    board = {(x, y): i % 2 for i, (x, y, _) in enumerate(game.moves)}
    won = place(board, tuple(point), len(board) % 2)
    game.moves.append([*point, ms])
    game.ticket = None
    game.live = {}
    game.changed = now
    if won or len(board) == SIZE**2:
        game.state = "finished"
        game.reason = "five" if won else "full"
    else:
        game.state = "human"


def undo(game, data, now):
    ply = data.get("ply")
    count = len(game.moves)
    # A reply can arrive between the user's click and this transaction.
    if (
        type(ply) is not int
        or ply <= game.human
        or not (count == ply or (count == ply + 1 and ply % 2 != game.human))
    ):
        return error("stale")
    # Remove the most recent human move and its reply, if already received.
    target = count - (2 if count % 2 == game.human else 1)
    if target < game.setup_count:
        return error("stale")
    game.moves = game.moves[:target]
    game.reports = {k: v for k, v in game.reports.items() if int(k) <= target}
    if game.state not in ("paused", "waiting"):
        game.state = "human"
    game.reason, game.live, game.ticket = "", {}, None
    game.changed = game.seen = now
    game.revision += 1
    game.save()


@transaction.atomic
def release_session(request):
    tab = request.session.get("play_control")
    if tab and request.user.is_authenticated:
        host = lock_host()
        now = timezone.now()
        end_games(live().filter(owner=request.user, tab=tab), "leave", now)
        expire(host, now)
        promote(host, now)


def snapshot(game, en, since=0):
    engine = game.version.engine_id
    # A live report belongs to the next move, never to the cached prefix.
    reports = {k: v for k, v in game.reports.items() if int(k) > since}
    if game.live:
        reports[str(len(game.moves) + 1)] = game.live
    public = public_reports({"reports": reports}, engine, engine, en=en)
    for ply, item in reports.items():
        for key in ("depth", "nodes"):
            if key in item:
                public.setdefault(ply, {})[key] = item[key]
    return {
        "id": str(game.pk),
        "revision": game.revision,
        "engine": engine,
        "release": game.version_id,
        "human": game.human,
        "state": game.state,
        "editing": game.editing and game.state != "done",
        "setup_count": game.setup_count,
        "moves": game.moves[since:],
        "reason": game.reason,
        "seated": game.state in SEATED,
        "idle": game.state in ("human", "finished") and timezone.now() - game.last_play >= IDLE,
        "reports": public,
        "seat_ahead": waiting().filter(wait_number__lt=game.wait_number).count() if game.state == "waiting" else 0,
        "ahead": seated().filter(ticket__lt=game.ticket).count() if game.state == "queued" else 0,
    }


def game_response(game, request, data):
    en = english(request)
    # Never reuse already filtered comments across languages or moderation changes.
    scope = salted_hmac(
        "practice", repr((en, sorted(settings.MUTED_ENGINES), settings.BLOCKED_PHRASES))
    ).hexdigest()[:16]
    since = data.get("since")
    delta = (
        data.get("action") in ("state", "move")
        and data.get("scope") == scope
        and data.get("revision") == game.revision
        and type(since) is int
        and 0 <= since <= len(game.moves)
    )
    # Undo, setup, restart and editing all change the revision. Within a revision
    # committed moves and their annotations are append-only.
    payload = snapshot(game, en, since if delta else 0)
    state = {k: v for k, v in payload.items() if k not in ("moves", "reports")}
    key = (state, len(game.moves), game.live, scope)
    stamp = hashlib.blake2s(repr(key).encode(), digest_size=12).hexdigest()
    if delta:
        if data["action"] == "state" and since == len(game.moves) and data.get("stamp") == stamp:
            response = HttpResponse(status=204)
            if game.ticket is not None and not payload["ahead"]:
                response["X-Play-Turn"] = "1"
            return response
        for fixed in ("id", "revision", "engine", "release", "human", "setup_count"):
            del payload[fixed]
        payload["since"] = since
    else:
        payload["scope"] = scope
    payload["stamp"] = stamp
    return JsonResponse(payload, json_dumps_params={"ensure_ascii": False, "separators": (",", ":")})


@never_cache
@require_GET
@login_required
def page(request):
    project = selected_project(request)
    engines = ranked_engines(project).filter(active__status="passed", active__play_check=PLAY_PASSED)
    target = public_id(request, "engine") if "engine" in request.GET else None
    opponents = roster(engines)
    return render(
        request,
        "play.html",
        {
            "project": project,
            "opponents": opponents,
            "capacity": PLAY_CAPACITY,
            "tab": str(uuid4()),
            "target": target,
            "missing": bool(target and not any(e.pk == target for e in opponents)),
        },
    )


def read_body(request):
    try:
        if len(request.body) <= 8192:
            data = json.loads(request.body)
            if isinstance(data, dict):
                return data
    except (ValueError, RecursionError):
        pass
    return {}


def error(code, status=409):
    return JsonResponse({"error": code}, status=status)


@never_cache
@require_POST
def action(request):
    if not request.user.is_authenticated or not request.user.is_active:
        return error("session", 403)
    data = request.POST if request.content_type == "multipart/form-data" else read_body(request)
    # Only the player at the head of the CPU queue can benefit from waiting.
    # Cap even duplicate or abandoned requests at one thread per process.
    if (
        data.get("action") == "state"
        and data.get("wait") is True
        and not data.get("hidden")
        and notifications_available()
        and _browser_wait.acquire(blocking=False)
    ):
        try:
            with listening(worker=False):
                response = apply_action(request, data)
                if "X-Play-Turn" in response and notified(0.7):
                    response = apply_action(request, data)
                response["X-Play-Wait"] = "1"
                return response
        finally:
            _browser_wait.release()
    return apply_action(request, data)


@transaction.atomic
def apply_action(request, data):
    owner = request.user
    verb = data.get("action")
    try:
        tab = UUID(str(data.get("tab")))
    except ValueError:
        return error("invalid", 400)
    hidden = data.get("hidden") is True
    games = PlayGame.objects.filter(owner=owner).select_related("version__engine").defer("version__sketch")
    if verb not in ("start", "resume"):
        try:
            key = UUID(str(data.get("id")))
        except ValueError:
            return error("invalid", 400)
        games = games.filter(pk=key)
    if verb == "start":
        points = data.get("setup", [])
        if not isinstance(points, list):
            return error("illegal_setup", 400)
        try:
            if points:
                opening_board(points)
        except ValueError:
            return error("illegal_setup", 400)
        moves = [[x, y, None] for x, y in points]
    if verb == "state":
        now = timezone.now()
        game = games.filter(seen__gt=now - timedelta(seconds=5)).first()
        if (
            game
            and game.tab == tab
            and game.hidden == hidden
            and (game.state == "done" or not expired_reason(game, now))
        ):
            return game_response(game, request, data)
    host = lock_host()
    now = timezone.now()
    expire(host, now)
    # Do not promote a caller who is cancelling, or displace an idle player
    # before a departing or switching player has vacated their own seat.
    if verb not in ("end", "resign", "leave", "start"):
        promote(host, now)
    if verb == "start":
        if not online(host, now):
            return error("offline", 503)
        engine, human = data.get("engine"), data.get("human")
        if type(engine) is not int or not 0 < engine < 2**63 or type(human) is not int or human not in (0, 1):
            return error("invalid", 400)
        version = active_versions().filter(engine_id=engine, play_check=PLAY_PASSED).only("engine_id").first()
        if not version or data.get("release", version.pk) != version.pk:
            return error("unsupported")
        previous = games.exclude(state="done").first()
        if previous and str(previous.pk) != data.get("id"):
            return error("busy")
        if previous and previous.tab != tab:
            return error("transferred")
        if previous and data.get("revision", previous.revision) != previous.revision:
            return error("stale")
        if previous and previous.version_id == version.pk:
            # Keep the seat or waiting position, revoke only the old CPU ticket.
            game = previous
            game.human, game.seen, game.changed = human, now, now
            game.revision += 1
            game.editing = False
            game.setup_count, game.moves = len(moves), moves
            game.reports, game.live, game.reason, game.ticket = {}, {}, "", None
            if game.state == "paused":
                request_seat(game, host, now)
            elif game.state != "waiting":
                game.state = "human"
                if len(moves) % 2 != human:
                    enqueue(game, host, now)
        else:
            if previous:
                end_games(games.filter(pk=previous.pk), "switched", now)
            game = PlayGame(
                owner=owner,
                human=human,
                version=version,
                changed=now,
                seen=now,
                setup_count=len(moves),
                moves=moves,
            )
            request_seat(game, host, now)
        game.tab, game.hidden = tab, hidden
        game.save()
    elif verb == "resume":
        game = games.exclude(state="done").first()
        if not game:
            return JsonResponse({})
        if game.tab != tab and data.get("takeover") is not True:
            return error("busy")
        game.tab, game.hidden, game.seen = tab, hidden, now
        game.save(update_fields=["seen", "tab", "hidden"])
    else:
        game = games.first()
        if not game:
            return error("expired", 404)
        if game.tab != tab:
            return error("transferred")
        if game.state == "done":
            if verb == "undo":
                return error("expired")
            return game_response(game, request, data)
        if verb in ("move", "undo") and game.editing:
            return error("stale")
        if verb in ("move", "undo", "edit", "cancel_edit") and data.get("revision", 0) != game.revision:
            return error("stale")
        if verb in ("end", "leave", "resign") and str(data.get("revision", game.revision)) != str(game.revision):
            return error("stale")
        visibility_changed = game.hidden != hidden
        game.hidden = hidden
        if verb in ("end", "resign", "leave"):
            game.state, game.reason, game.ticket, game.wait_number = "done", verb, None, None
            game.live, game.changed = {}, now
            game.save()
            promote(host, now)
        elif verb in ("edit", "cancel_edit"):
            editing = verb == "edit"
            if game.editing == editing:
                return error("stale")
            # Keep the original moves and reports until the draft is applied.
            # Invalidate any in-flight worker result without giving up the seat.
            game.editing = editing
            game.revision += 1
            game.seen = game.changed = now
            if editing:
                if game.ticket is not None:
                    game.ticket, game.live, game.state = None, {}, "human"
            elif not game.reason and len(game.moves) % 2 != game.human:
                if game.state == "paused":
                    request_seat(game, host, now)
                elif game.state == "human":
                    enqueue(game, host, now)
            game.save()
        elif verb == "undo":
            if failure := undo(game, data, now):
                return failure
        elif verb == "move":
            if (
                game.state not in ("human", "paused")
                or game.reason
                or type(data.get("ply")) is not int
                or data["ply"] != len(game.moves)
            ):
                return error("stale")
            paused = game.state == "paused"
            try:
                place_stone(game, data.get("point"), None, now)
            except Fault:
                return error("illegal", 400)
            game.seen = game.last_play = now
            if paused:
                # Record the waking move exactly once, even if all seats are busy.
                game.revision += 1
                if game.reason:
                    game.state = "paused"
                else:
                    request_seat(game, host, now)
            elif not game.reason:
                enqueue(game, host, now)
            game.save()
        elif verb == "state":
            if visibility_changed or now - game.seen >= timedelta(seconds=5):
                game.seen = now
                game.save(update_fields=["seen", "hidden"])
        else:
            return error("invalid", 400)
    if verb in ("start", "move", "undo", "resume", "cancel_edit") or (verb == "state" and visibility_changed):
        audit.record_play(game, verb, now)
    if verb in ("start", "resume"):
        request.session["play_control"] = str(tab)
    if verb in ("undo", "edit", "leave", "end", "resign", "start"):
        wake_worker()
    return game_response(game, request, data)


def accept_result(game, data, now):
    problem = data.get("fault")
    ms = data.get("ms")
    if isinstance(problem, str) and problem in PLAY_FAULTS | {"unavailable", "busy"}:
        game.reason = problem
    elif type(ms) is not int or not 0 <= ms <= PLAY_MS:
        game.reason = "unavailable"
    else:
        try:
            place_stone(game, data.get("point"), ms, now)
        except Fault:
            game.reason = "illegal"
        else:
            if report := play_report(data.get("report")):
                game.reports[str(len(game.moves))] = report
    if game.reason and game.state != "finished":
        game.state, game.ticket, game.live, game.changed = "done", None, {}, now
    game.save()


def dispatch(host, now, *, empty=False):
    # The durable ticket belongs to the turn, not to the game or browser.
    # A transport retry may repeat a ready request whose reply was lost.
    game = (
        None
        if empty
        else (
            PlayGame.objects.filter(state__in=("loading", "queued"))
            .order_by("ticket")
            .select_related("version")
            .only("id", "revision", "ticket", "moves", "state", "version__fingerprint")
            .first()
        )
    )
    if game:
        if game.state == "queued":
            game.changed, game.state = now, "loading"
            game.save(update_fields=["changed", "state"])
        version = game.version
        job = {"id": game.sandbox_id, "ticket": game.ticket, "moves": [m[:2] for m in game.moves]}
    else:
        if not empty and seated().count() >= PLAY_CAPACITY:
            return
        version = (
            active_versions()
            .filter(
                Q(play_retry_after=None) | Q(play_retry_after__lte=now),
                play_check__isnull=True,
            )
            .order_by("id")
            .only("fingerprint")
            .first()
        )
        if not version:
            return
        host.checking_id = version.pk
        job = {"check": True}
    return {**job, "version": version.pk, "digest": version.fingerprint}


@worker_only
@require_POST
def poll(request):
    data = read_body(request)
    try:
        worker = UUID(request.headers.get("X-Lease", ""))
    except ValueError:
        return error("worker", 400)
    if (
        data.get("wait") is True
        and data.get("ready") is True
        and not data.get("task")
        and notifications_available()
    ):
        with listening(worker=True):
            reply = exchange(worker, data)
            if isinstance(reply, dict) and not reply["job"]:
                if notified(2):
                    reply = exchange(worker, data)
                if isinstance(reply, dict):
                    reply["waited"] = True
    else:
        reply = exchange(worker, data)
    if isinstance(reply, HttpResponse):
        return reply
    return JsonResponse(reply, json_dumps_params={"separators": (",", ":")})


@transaction.atomic
def exchange(worker, data):
    host = lock_host()
    now = timezone.now()
    if host.worker != worker and host.heartbeat and now - host.heartbeat < OFFLINE:
        return error("occupied")
    empty = not data.get("task") and not live().exists()
    if empty:
        PlayGame.objects.filter(state="done", changed__lt=now - RETAIN).delete()
        if not online(host, now):
            host.checking_id = None
    else:
        expire(host, now)
    host.worker, host.heartbeat = worker, now
    task = data.get("task")
    job = None
    if isinstance(task, dict):
        result = data.get("result")
        if task.get("check") is True:
            if host.checking_id and host.checking_id == task.get("version") and isinstance(result, dict):
                check = checked_practice(result.get("play_check"))
                active_versions().filter(pk=host.checking_id, play_check__isnull=True).update(
                    play_check=check, play_retry_after=None if check else now + timedelta(minutes=5)
                )
                host.checking_id = None
        elif type(task.get("ticket")) is int and 0 < task["ticket"] < 2**63:
            game = live().filter(state__in=["loading", "thinking"], ticket=task["ticket"]).first()
            if game and task.get("id") == game.sandbox_id:
                if isinstance(result, dict):
                    accept_result(game, result, now)
                    wake_player()
                elif isinstance(data.get("progress"), dict):
                    info = play_report(data["progress"])
                    if game.state != "thinking" or info != game.live:
                        if game.state != "thinking":
                            game.changed = now
                        game.state, game.live = "thinking", info
                        game.save(update_fields=["changed", "state", "live"])
                        wake_player()
    if not empty:
        promote(host, now)
    if (
        (not task or isinstance(data.get("result"), dict))
        and data.get("ready") is True
        and not settings.QUEUE_DRAIN_FILE.is_file()
        and (empty or not seated().filter(state="thinking").exists())
    ):
        host.checking_id = None
        job = dispatch(host, now, empty=empty)
    host.save()
    return {
        "keep": []
        if empty
        else [
            game.sandbox_id
            for game in seated().filter(editing=False).exclude(state="finished").only("id", "revision")
        ],
        "job": job,
    }


@worker_only
@require_GET
def package(request, version):
    host = PlayHost.objects.filter(pk=1).first()
    if not host or str(host.worker) != request.headers.get("X-Lease") or not online(host, timezone.now()):
        return HttpResponse(status=409)
    if version != host.checking_id and not live().filter(version_id=version, state="loading").exists():
        return HttpResponse(status=403)
    release = active_versions().filter(pk=version).only("package").first()
    if not release:
        return HttpResponse(status=409)
    try:
        source = release.package.open()
    except (OSError, ValueError):
        return HttpResponse(status=503)
    return package_response(source)
