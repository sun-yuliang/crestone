"""Hourly operational statistics. All measurements use the server's clock."""

from datetime import timedelta
from datetime import timezone as zone

from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Count, F, Q, Sum
from django.db.models.functions import Greatest, TruncHour
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST

from . import play
from .models import AuditHour, AuditMember, ForumPost, Game, PlayGame, Version
from .projects import GOMOKU, selected_project
from .views import english, is_administrator

HOUR = timedelta(hours=1)
DISPLAY = zone(timedelta(hours=8))
WINDOWS = (1, 3, 7, 30)
NEW_METRICS = ("players", "starts", "moves", "peak", "accounts", "topics", "replies")
HISTORICAL = ("submissions", "authors", "passed", "pending", "failed", "agent", "web", "games")


PANELS = (
    (
        "play",
        "人机对战",
        "Human challenges",
        (
            ("players", "对战人数", "Players"),
            ("starts", "开局次数", "Starts"),
            ("peak", "同时对战峰值", "Peak concurrent"),
            ("moves", "玩家落子", "Human moves"),
        ),
    ),
    (
        "entries",
        "引擎提交",
        "Submissions",
        (
            ("submissions", "提交次数", "Submitted"),
            ("authors", "提交人数", "Authors"),
            ("passed", "通过", "Passed"),
            ("failed", "未通过", "Failed"),
            ("pending", "待验证", "Pending"),
            ("agent", "自动提交", "Automated"),
            ("web", "网页提交", "Web"),
        ),
    ),
    (
        "site",
        "平台活跃度",
        "Site activity",
        (
            ("accounts", "活跃账号", "Active accounts"),
            ("topics", "新帖", "Topics"),
            ("replies", "回复", "Replies"),
            ("games", "天梯对局", "Ladder games"),
        ),
    ),
)


def hour_of(stamp):
    return stamp.replace(minute=0, second=0, microsecond=0)


def playing(project, now):
    # Count only connected, foreground seats in active play. Waiting, setup,
    # completed and idle seats are not concurrent players.
    return PlayGame.objects.filter(
        version__engine__project=project,
        state__in=("human", "queued", "loading", "thinking"),
        hidden=False,
        editing=False,
        seen__gt=now - play.DISCONNECT,
        changed__gt=now - play.IDLE,
    )


def record(user_id, project, now, action=None):
    slot, _ = AuditHour.objects.get_or_create(project=project, hour=hour_of(now), defaults={"first_seen": now})
    member, created = AuditMember.objects.get_or_create(slot=slot, user_id=user_id, defaults={"seen": now})
    if not action and not created and now - member.seen < timedelta(seconds=45):
        return
    active = set(playing(project, now).values_list("owner_id", flat=True))
    if len(active) > slot.peak:
        AuditHour.objects.filter(pk=slot.pk, peak__lt=len(active)).update(peak=len(active))
    changes = {"seen": Greatest("seen", now)}
    if action in ("start", "move", "undo") or user_id in active:
        changes["played"] = True
    if action == "start":
        changes["starts"] = F("starts") + 1
    if action == "move":
        changes["moves"] = F("moves") + 1
    AuditMember.objects.filter(pk=member.pk).update(**changes)


def record_play(game, action, now):
    if not game.hidden or action in ("start", "move", "undo"):
        record(game.owner_id, GOMOKU, now, action)


@never_cache
@require_POST
@transaction.atomic
def presence(request):
    if not request.user.is_authenticated or not request.user.is_active:
        raise PermissionDenied
    record(request.user.pk, selected_project(request).key, timezone.now())
    return HttpResponse(status=204)


def bucketed(queryset, timestamp, **aggregates):
    return queryset.order_by().annotate(bucket=TruncHour(timestamp)).values("bucket").annotate(**aggregates)


def build_report(project, days, now):
    current = hour_of(now)
    start = current - (24 * days - 1) * HOUR
    slots = AuditHour.objects.filter(project=project)
    since = slots.order_by("hour").values_list("first_seen", flat=True).first() or now
    rows = {}
    for i in range(24 * days):
        hour = start + i * HOUR
        local = hour.astimezone(DISPLAY)
        rows[hour] = {
            "label": local.strftime("%m-%d %H:00"),
            "hour": local.hour,
            **dict.fromkeys(NEW_METRICS, 0 if hour + HOUR > since else None),
            **dict.fromkeys(HISTORICAL, 0),
        }

    activity = AuditMember.objects.filter(slot__project=project, slot__hour__range=(start, current))
    for slot in slots.filter(hour__range=(start, current)).annotate(
        accounts=Count("members"),
        players=Count("members", filter=Q(members__played=True)),
        starts=Sum("members__starts", default=0),
        moves=Sum("members__moves", default=0),
    ):
        rows[slot.hour].update(
            accounts=slot.accounts, players=slot.players, starts=slot.starts, moves=slot.moves, peak=slot.peak
        )

    entries = Version.objects.filter(
        engine__project=project, submitted_by__isnull=False, created__range=(start, now)
    )
    for record in bucketed(
        entries,
        "created",
        submissions=Count("pk"),
        authors=Count("submitted_by", distinct=True),
        passed=Count("pk", filter=Q(status="passed")),
        pending=Count("pk", filter=Q(status="pending")),
        agent=Count("pk", filter=Q(device__isnull=False)),
    ):
        row = rows[record.pop("bucket")]
        row.update(record)
        row["failed"] = row["submissions"] - row["passed"] - row["pending"]
        row["web"] = row["submissions"] - row["agent"]
    games = Game.objects.filter(black__engine__project=project, ended_at__range=(start, now))
    for record in bucketed(games, "ended_at", games=Count("pk")):
        rows[record["bucket"]]["games"] = record["games"]
    posts = ForumPost.objects.filter(project=project, created__range=(start, now))
    for record in bucketed(posts, "created", topics=Count("pk", filter=Q(thread=None)), replies=Count("thread")):
        rows[record.pop("bucket")].update(record)

    totals = {key: sum(row[key] or 0 for row in rows.values()) for key in NEW_METRICS + HISTORICAL}
    totals["peak"] = max(row["peak"] or 0 for row in rows.values())
    totals["authors"] = entries.order_by().values("submitted_by").distinct().count()
    totals.update(
        activity.aggregate(
            accounts=Count("user", distinct=True), players=Count("user", distinct=True, filter=Q(played=True))
        )
    )
    decided = totals["passed"] + totals["failed"]
    totals["rate"] = f"{100 * totals['passed'] / decided:.1f}%" if decided else "—"

    # Exclude the current hour and the partially observed first hour from means.
    full = [row for stamp, row in rows.items() if since <= stamp < current]

    def average(key):
        complete = full if key in NEW_METRICS else list(rows.values())[:-1]
        return f"{sum(row[key] for row in complete) / len(complete):.2f}" if complete else "—"

    averages = []
    for h in range(24):
        group = {"label": f"{h:02d}:00"}
        for key in NEW_METRICS + HISTORICAL:
            samples = [
                row[key]
                for stamp, row in rows.items()
                if stamp < current and row["hour"] == h and (key in HISTORICAL or stamp >= since)
            ]
            group[key] = round(sum(samples) / len(samples), 2) if samples else None
        averages.append(group)
    return {
        "days": days,
        "windows": WINDOWS,
        "totals": totals,
        "avg": {key: average(key) for key in ("players", "starts", "submissions", "authors")},
        "start": start.astimezone(DISPLAY).strftime("%m-%d %H:%M"),
        "now": now.astimezone(DISPLAY).strftime("%m-%d %H:%M"),
        "since": since.astimezone(DISPLAY).strftime("%Y-%m-%d %H:%M"),
        "partial": start < since,
        "charts": {"hours": list(rows.values()), "averages": averages},
        **live_counts(project, now),
    }


def live_counts(project, now):
    online = AuditMember.objects.filter(slot__project=project, seen__gt=now - timedelta(minutes=5))
    return {
        "online": online.values("user").distinct().count(),
        "playing": playing(project, now).count(),
        "waiting": PlayGame.objects.filter(version__engine__project=project, state="waiting").count(),
        "queue": Version.objects.filter(
            engine__project=project, status="pending", submitted_by__isnull=False
        ).count(),
    }


@never_cache
@require_GET
def dashboard(request):
    if not is_administrator(request.user):
        raise PermissionDenied
    project = selected_project(request)
    if request.GET.get("live") == "1":
        return JsonResponse(live_counts(project.key, timezone.now()))
    value = request.GET.get("days", "7")
    if value not in {str(days) for days in WINDOWS}:
        raise Http404
    report = build_report(project.key, int(value), timezone.now())
    en = english(request)
    report["panels"] = [
        (
            key,
            label_en if en else label,
            [
                (metric, name_en if en else name, report["totals"][metric], report["avg"].get(metric))
                for metric, name, name_en in metrics
            ],
        )
        for key, label, label_en, metrics in PANELS
    ]
    return render(request, "audit.html", {"project": project, **report})
