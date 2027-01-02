"""Read-only views and aggregates for settled games and historical versions."""

import hashlib
from functools import cached_property, wraps

from django.core.paginator import Paginator
from django.db.models import Case, Count, Exists, F, OuterRef, Q, Subquery, Sum, When
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

from .messages import public_reports
from .models import RESULT_FIELDS, Engine, Game, RatingPoint, Version
from .projects import public_id, selected_project
from .ratings import BASE


def history(project, *, with_record=False):
    games = Game.objects.all()
    if not with_record:
        games = games.defer("record").annotate(has_record=Q(record__isnull=False))
    return (
        games.filter(
            black__engine__project=project.key, white__engine__project=project.key, job__finished__isnull=False
        )
        .select_related("black__engine", "white__engine")
        .defer("black__sketch", "white__sketch")
        .order_by("-ended_at", "-id")
    )


def game_count(project):
    # Each settled game contributes one result to both versions.
    versions = Version.objects.filter(engine__project=project.key)
    total = versions.aggregate(n=Sum(F("wins") + F("draws") + F("losses")))["n"]
    return (total or 0) // 2


class GamePages(Paginator):
    def __init__(self, matches, project):
        self.project = project
        super().__init__(matches, 30)

    @cached_property
    def count(self):
        return game_count(self.project)


LADDER_ORDER = ("-rating", "id")
NEARBY_OPPONENTS = 9


def ranked_engines(project):
    return Engine.objects.filter(project=project.key, active__isnull=False).order_by(*LADDER_ORDER)


def roster(engines):
    """Load both directions of the current release link in one query."""
    rows = list(engines.select_related("active", "owner__github").defer("active__sketch"))
    for engine in rows:
        engine.active.engine = engine
    return rows


def content_tag(*parts):
    return hashlib.blake2s(repr(parts).encode(), digest_size=16).hexdigest()


def poll_results(view):
    """Skip rendering for unchanged background polls. Navigation always uses the full view."""

    @wraps(view)
    def wrapped(request):
        previous = request.headers.get("X-Ladder-Revision")
        if previous is None:
            return view(request)
        # Read before rendering so a concurrent commit can only cause an extra refresh.
        project = selected_project(request)
        rows = ranked_engines(project).order_by("pk").values_list("pk", "active_id", "rating", *RESULT_FIELDS)
        revision = content_tag(project.key, list(rows))
        if previous == revision:
            return HttpResponse(status=204)
        response = view(request)
        response["X-Ladder-Revision"] = revision
        return response

    return wrapped


def result_filters(selected):
    black = Q(black__engine=selected)
    white = Q(white__engine=selected)
    return {
        "win": (black & Q(result="black")) | (white & Q(result="white")),
        "draw": Q(result="draw"),
        "loss": (black & Q(result="white")) | (white & Q(result="black")),
    }


def game_results(selected):
    filters = result_filters(selected)
    return {
        "wins": Count("pk", filter=filters["win"]),
        "draws": Count("pk", filter=filters["draw"]),
        "losses": Count("pk", filter=filters["loss"]),
    }


def record_fields(selected):
    def own_sum(field):
        own = Case(When(black__engine=selected, then=f"black_{field}"), default=f"white_{field}")
        return Sum(own, filter=Q(black_moves__isnull=False), default=0)

    return {**game_results(selected), "clock_ms": own_sum("ms"), "move_count": own_sum("moves")}


def public_engines(project):
    passed = Version.objects.filter(engine_id=OuterRef("pk"), status="passed")
    return Engine.objects.filter(Exists(passed), project=project.key).select_related("owner__github")


def release_history(engine, version_id):
    latest = RatingPoint.objects.filter(version_id=OuterRef("pk")).order_by("-games")
    releases = list(
        engine.versions.filter(status="passed")
        .defer("sketch")
        .annotate(
            elo=Subquery(latest.values("rating")[:1]),
            rebuilt=Exists(latest.filter(reconstructed=True)),
        )
        .order_by("created", "pk")
    )
    previous = None
    trend = []
    for v in releases:
        if v.pk == engine.active_id:
            v.elo = engine.rating
        elif v.elo is None and not v.games:
            v.elo = BASE
        v.delta = round(v.elo) - round(previous) if previous is not None and v.elo is not None else None
        previous = v.elo
        trend.append([v.display_label, round(v.elo) if v.elo is not None else None, v.pk])
    releases.reverse()
    releases.sort(key=lambda v: v.pk != engine.active_id)
    version = next((v for v in releases if v.pk == version_id), None) if version_id else releases[0]
    if not version:
        raise Http404
    samples = version.ratings.filter(games__lte=version.games).order_by("games").values_list("games", "rating")
    curve = {0: round(BASE)}
    for games, rating in samples:
        curve[games] = round(rating)
    # The ladder can move between this release's own games.
    if version.elo is not None:
        curve[version.games] = round(version.elo)
    return {
        "versions": releases,
        "version": version,
        "current": version.pk == engine.active_id,
        "trend": trend,
        "curve": list(curve.items()),
        "rebuilt": any(v.rebuilt for v in releases),
    }


def opponent_records(project, selected, matches, current):
    # Aggregate by stable engine identity before applying any detail filters.
    rival = Case(When(black__engine=selected, then="white__engine_id"), default="black__engine_id")
    records = matches.order_by().values(rival=rival).annotate(**record_fields(selected))
    if current:
        ladder = ranked_engines(project)
        ids = list(ladder.values_list("pk", flat=True))
        index = ids.index(selected.pk)
        start = max(0, min(index - NEARBY_OPPONENTS // 2, len(ids) - NEARBY_OPPONENTS - 1))
        ranks = {pk: i for i, pk in enumerate(ids[start : start + NEARBY_OPPONENTS + 1], start + 1)}
        rank = ranks.pop(selected.pk)
        window = roster(ladder.filter(pk__in=ranks))
        opponents = [e.active_id for e in window]
        records = records.filter(Q(black_id__in=opponents) | Q(white_id__in=opponents), job__opening__isnull=False)
    totals = {row["rival"]: Version(**{k: row[k] for k in RESULT_FIELDS}) for row in records}
    if not current:
        rank, ranks = None, {}
        window = Engine.objects.filter(pk__in=totals).select_related("owner__github").order_by("name")
    rows = [{"rank": ranks.get(e.pk), "engine": e, "record": totals.get(e.pk, Version())} for e in window]
    rows.sort(key=lambda row: row["rank"] if current else -row["record"].games)
    return rank, rows


def game_details(request, selected, matches):
    opponent = request.GET.get("opponent", "").replace("\0", "").strip()[:32]
    against = None
    if request.GET.get("against"):
        pk = public_id(request, "against")
        against = get_object_or_404(
            Version.objects.select_related("engine"), pk=pk, status="passed", engine__project=selected.project
        )
        if against.engine_id == selected.pk:
            raise Http404
        if "opponent" not in request.GET or opponent.casefold() == against.engine.name.casefold():
            opponent = against.engine.name
            matches = matches.filter(Q(black=against) | Q(white=against), job__opening__isnull=False)
        else:
            against = None
    if opponent and not against:
        rivals = Engine.objects.filter(project=selected.project).exclude(pk=selected.pk)
        exact = rivals.filter(name__iexact=opponent).first()
        found = [exact] if exact else rivals.filter(name__icontains=opponent)
        matches = matches.filter(Q(black__engine__in=found) | Q(white__engine__in=found))
    filters = result_filters(selected)
    result = request.GET.get("result", "")
    if result in filters:
        matches = matches.filter(filters[result])
    else:
        result = ""
    return matches, {
        "opponent": opponent,
        "against": against,
        "result": result,
        "stats": matches.aggregate(**game_results(selected)) if opponent or result else None,
        "expanded": opponent or result or request.GET.get("page") or request.GET.get("details"),
    }


@never_cache
@require_GET
@poll_results
def games(request):
    project = selected_project(request)
    query = request.GET.get("q", "").replace("\0", "").strip()[:39]
    engines = public_engines(project)
    selected = None
    matches = history(project)
    context = {
        "frame": "fragment.html" if "X-Ladder-Revision" in request.headers else "base.html",
        "project": project,
        "query": query,
        "roster": engines.order_by("name").values_list("name", flat=True),
    }
    if request.GET.get("engine"):
        selected = get_object_or_404(engines, pk=public_id(request, "engine"))
    elif query:
        name = query.lstrip("@") or query
        found = engines.filter(Q(name__icontains=query) | Q(owner__github__login__icontains=name)).order_by("name")
        suggestions = list(found[:8])
        selected = suggestions[0] if len(suggestions) == 1 else found.filter(name__iexact=query).first()
        if not selected:
            context["suggestions"] = suggestions
            matches = matches.filter(Q(black__engine__in=found) | Q(white__engine__in=found))
    elif request.GET.get("version"):
        raise Http404
    elif request.user.is_authenticated and not request.GET.get("all"):
        selected = engines.filter(owner=request.user).first()
        if not selected:
            return render(request, "games.html", {**context, "no_release": True})
    if selected:
        version_id = None
        if request.GET.get("version") not in (None, "", "current"):
            version_id = public_id(request, "version")
        context.update(release_history(selected, version_id))
        version = context["version"]
        matches = matches.filter(Q(black=version) | Q(white=version))
        rank, rows = opponent_records(project, selected, matches, context["current"])
        matches, details = game_details(request, selected, matches)
        context.update(details, selected=selected, rank=rank, opponents=rows, nearby_limit=NEARBY_OPPONENTS)
    elif request.GET.get("version"):
        raise Http404
    pages = Paginator(matches, 30) if query or selected else GamePages(matches, project)
    context["games"] = pages.get_page(request.GET.get("page"))
    return render(request, "games.html", context)


@never_cache
@require_GET
def replay(request, pk):
    project = selected_project(request)
    game = get_object_or_404(history(project, with_record=True), pk=pk, record__isnull=False)
    record = game.record
    opening = record["opening"]
    moves = [(point, None) for point in opening]
    moves.extend(([x, y], ms) for x, y, ms in record["moves"])
    keys = ("q", "engine", "version", "opponent", "result", "page", "all", "against", "details")
    query = {k: request.GET[k] for k in keys if request.GET.get(k)}
    back = reverse(
        "games", query={"project": project.key, **query}, fragment="history" if query.get("details") else None
    )
    return render(
        request,
        "replay.html",
        {
            "project": project,
            "game": game,
            "points": [point for point, _ in moves],
            "reports": public_reports(
                record, game.black.engine_id, game.white.engine_id, en=request.COOKIES.get("lang") == "en"
            ),
            "moves": moves,
            "back": back,
            "opening_length": len(opening),
        },
    )
