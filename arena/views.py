import re
from datetime import datetime, timedelta

from django.conf import settings
from django.contrib import auth
from django.contrib.auth.decorators import login_required
from django.contrib.auth.models import User
from django.core.cache import cache
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Q
from django.http import FileResponse, Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.gzip import gzip_page
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from worker.gomoku import SAMPLE_OPENING, board_command, opening_board

from .detection import CANDIDATES, HIGH_PERCENT, REVIEW_PERCENT
from .messages import public_reports
from .models import (
    RESULT_FIELDS,
    Engine,
    Game,
    Opening,
    Runtime,
    SiteBanner,
    SubmissionDevice,
    Version,
)
from .projects import GOMOKU, PROJECTS, public_id, selected_project
from .results import content_tag, poll_results, ranked_engines, roster
from .similarity import results as similarity_results
from .similarity import schedule_comparisons
from .submissions import (
    SubmissionError,
    account_engine,
    availability,
    enqueue,
    save_engine_name,
)


@never_cache
def error_page(request, exception, *, status):
    if request.path.startswith(("/api/", "/queue/", "/submit/")):
        return JsonResponse({"error": "forbidden" if status == 403 else "not_found"}, status=status)
    return render(request, "error.html", {"status": status, "target": "/"}, status=status)


def english(request):
    return request.COOKIES.get("lang") == "en"


def navigation(request):
    return {
        "en": english(request),
        "administrator": is_administrator(request.user),
        "public_banner": SiteBanner.visible_text,
        "project_options": PROJECTS.values(),
        "project": PROJECTS.get(request.GET.get("project"), PROJECTS[GOMOKU]),
    }


def message(request, zh, en):
    return en if english(request) else zh


def standings(project, ranked, en):
    # Cache only public rows, without a request, session or CSRF context.
    # The key includes display metadata which can change between settlements.
    rows = []
    for e in ranked:
        account = getattr(e.owner, "github", None)
        rows.append(
            (
                e.pk,
                e.name,
                e.owner_id,
                account and account.pk,
                account and account.login,
                e.active_id,
                e.active.label,
                e.active.created,
                e.active.playable,
                e.rating,
                *(getattr(e, field) for field in RESULT_FIELDS),
            )
        )
    key = content_tag(project.key, en, rows)
    html = cache.get_or_set(
        "standings:" + key,
        lambda: render_to_string(
            "standings.html", {"engines": ranked, "ranked": True, "project": project, "en": en}
        ),
        60,
    )
    return key, html


@gzip_page
def standings_response(request, key, html):
    response = HttpResponse(status=204) if request.headers.get("X-Standings") == key else HttpResponse(html)
    response["X-Standings"] = key
    return response


@never_cache
@require_GET
@poll_results
def ladder(request):
    project = selected_project(request)
    ranked = roster(ranked_engines(project))
    key, html = standings(project, ranked, english(request))
    if request.GET.get("standings") == "1":
        return standings_response(request, key, html)
    scores = sorted((e.pk, e.active_id, e.rating, *(getattr(e, field) for field in RESULT_FIELDS)) for e in ranked)
    return render(
        request,
        "ladder.html",
        {
            "project": project,
            "ranking": html,
            "ranking_key": key,
            "score_revision": content_tag(project.key, scores),
            "engines": ranked,
            "total": sum(e.games for e in ranked) // 2,
            "broadcast": recent_games(project, request.user.pk, en=english(request))
            if project.key == GOMOKU
            else None,
        },
    )


BROADCAST_COUNT = 6


def recent_games(project, author, count=BROADCAST_COUNT, after=None, known=(), *, mine=False, en=False):
    # A verified leg is ready to watch even while the return game is running.
    # The standings and replay archive still wait for the pair to settle.
    games = Game.objects.filter(
        job__slot__gt=0,
        record__isnull=False,
        black__engine__project=project.key,
        white__engine__project=project.key,
    ).order_by("-ended_at", "-pk")
    if mine:
        active = (
            Engine.objects.filter(project=project.key, owner_id=author).values_list("active_id", flat=True).first()
        )
        if not active:
            return {"games": [], "cursor": None, "active": None}
        games = games.filter(Q(black_id=active) | Q(white_id=active))
    if after is not None:
        try:
            stamp, key = after.split(",")
            ended, pk = datetime.fromisoformat(stamp), int(key)
        except (ValueError, OverflowError):
            raise Http404 from None
        if ended.utcoffset() != timedelta(0) or not 0 < pk < 2**63:
            raise Http404
        # Use the referee's clock. A late report must not rewind the broadcast.
        games = games.filter(ended_at__gte=ended).exclude(ended_at=ended, pk__lte=pk)

    # Limit by the referee's clock before ranking. Stable ties keep that order.
    rows = games.values(
        "pk",
        "ended_at",
        "black__engine_id",
        "white__engine_id",
        "black__engine__name",
        "white__engine__name",
        "result",
        "reason",
        "record",
        "black__label",
        "white__label",
        "black__engine__owner_id",
        "white__engine__owner_id",
        "black__engine__rating",
        "white__engine__rating",
    )[:BROADCAST_COUNT]

    def priority(row):
        black, white = row["black__engine__rating"], row["white__engine__rating"]
        if author and row["black__engine__owner_id"] == author:
            return True, white
        if author and row["white__engine__owner_id"] == author:
            return True, black
        return False, max(black, white)

    items = []
    newest = None
    ranked = sorted(((priority(row), row) for row in rows), key=lambda pair: pair[0], reverse=True)
    for (preferred, _), row in ranked[:count]:
        record = row["record"]
        position = (row["ended_at"], row["pk"])
        if newest is None or position > newest:
            newest = position
        if str(row["pk"]) in known:
            items.append({"id": str(row["pk"])})
            continue
        reports = public_reports(record, row["black__engine_id"], row["white__engine_id"], en=en)
        items.append(
            {
                "id": str(row["pk"]),
                "black": row["black__engine__name"],
                "white": row["white__engine__name"],
                "black_version": row["black__label"],
                "white_version": row["white__label"],
                "opening": record["opening"],
                "moves": record["moves"],
                **({"reports": reports} if reports else {}),
                "fault_ms": record.get("fault_ms", 0),
                "winner": row["result"],
                "reason": row["reason"],
                "preferred": preferred,
            }
        )
    cursor = f"{newest[0].isoformat()},{newest[1]}" if newest else after
    feed = {"games": items, "cursor": cursor}
    if mine:
        feed["active"] = str(active)
    return feed


@require_GET
@never_cache
@gzip_page
def broadcasts(request):
    mine = request.GET.get("mine") == "1"
    if mine and not request.user.is_authenticated:
        return JsonResponse({"error": "login_required"}, status=403)
    # Public sorting hints cannot select the account for the personal feed.
    author = request.user.pk if mine or "author" not in request.GET else public_id(request, "author")
    count = public_id(request, "count") if "count" in request.GET else BROADCAST_COUNT
    if count > BROADCAST_COUNT:
        raise Http404
    known = request.GET.getlist("known")[:BROADCAST_COUNT]
    # Public refreshes omit cookies, so use the language of the open page.
    en = request.GET.get("lang", request.COOKIES.get("lang")) == "en"
    return JsonResponse(
        recent_games(selected_project(request), author, count, request.GET.get("after"), known, mine=mine, en=en),
        json_dumps_params={"ensure_ascii": False, "separators": (",", ":")},
    )


@require_GET
@never_cache
def similarity(request):
    project = selected_project(request)
    query = request.GET.get("q", "").replace("\0", "").strip()[:64]
    component = request.GET.get("component")
    if component not in ("code", "weights"):
        component = "score"
    rows, checking = similarity_results(project, query, request.GET.get("page"), component)
    return render(
        request,
        "comparisons.html" if request.headers.get("X-Fragment") == "1" else "similarity.html",
        {
            "project": project,
            "query": query,
            "rows": rows,
            "review_percent": REVIEW_PERCENT,
            "high_percent": HIGH_PERCENT,
            "candidates": CANDIDATES,
            "component": component,
            "checking": checking,
        },
    )


def match_runtime():
    details = (
        Runtime.objects.filter(pk=1, updated__gt=timezone.now() - timedelta(minutes=10))
        .values_list("details", flat=True)
        .first()
    )
    if not isinstance(details, list) or len(details) not in (5, 6) or not all(isinstance(v, str) for v in details):
        return None
    system, arch, libc, cpp, flags, *cpu = details
    names = {"sse4_2": "SSE4.2", "bmi1": "BMI1", "bmi2": "BMI2"}
    features = [names.get(flag, flag.upper()) for flag in flags.split() if not flag.startswith("avx512")]
    extensions = [flag[6:].strip("_").upper() for flag in flags.split() if flag.startswith("avx512")]
    if "F" in extensions:
        features.append(f"AVX-512 ({', '.join(extensions)})")
    return {
        "system": system,
        "arch": arch,
        "libc": libc,
        "cpp": cpp,
        "features": " · ".join(features),
        "cpu": cpu[0] if cpu else "",
    }


# A complete five-stone reserve opening for illustration only. The validator
# keeps its independent three-stone BOARD fixture.
RULES_OPENING = ((12, 3), (9, 3), (11, 2), (12, 2), (8, 1))
SAMPLE_BOARD = board_command(opening_board(SAMPLE_OPENING), 1)


def guide_context(request):
    project = selected_project(request)
    return {
        "project": project,
        "origin": request.build_absolute_uri("/").rstrip("/"),
        "runtime": match_runtime(),
    }


@never_cache
@require_GET
def guide(request):
    context = guide_context(request)
    url = reverse("spec", query={"project": context["project"].key})
    context["spec_url"] = request.build_absolute_uri(url)
    return render(request, "guide.html", context)


def rules_context(project):
    count = Opening.objects.filter(project=project.key, active=True).count()
    return {
        "project": project,
        "sample": RULES_OPENING,
        "sample_board": SAMPLE_BOARD,
        "opening_count": count,
        "game_limit": 2 * count,
    }


@never_cache
@require_GET
def spec(request):
    context = guide_context(request)
    if context["project"].key != GOMOKU:
        raise Http404
    context.update(rules_context(context["project"]), en=True)
    return render(request, "agent.txt", context, content_type="text/plain; charset=utf-8")


@never_cache
@require_GET
def rules(request):
    return render(request, "rules.html", rules_context(selected_project(request)))


@never_cache
@require_GET
def engine(request, pk):
    # Old bookmarks and older submission clients still link here.
    engine = get_object_or_404(
        Engine.objects.filter(versions__status="passed").distinct(), pk=pk, project__in=PROJECTS
    )
    return redirect(reverse("games", query={"project": engine.project, "engine": engine.pk}))


@never_cache
@require_GET
def author(request, pk):
    owner = get_object_or_404(User.objects.select_related("github"), pk=pk, github__isnull=False)
    engines = roster(
        Engine.objects.filter(owner=owner, active__isnull=False, project__in=PROJECTS).order_by(
            "project", "-rating"
        )
    )
    return render(request, "author.html", {"author": owner, "engines": engines})


@require_POST
def signout(request):
    from .play import release_session

    release_session(request)
    auth.logout(request)
    return redirect("ladder")


def is_administrator(user):
    account = getattr(user, "github", None) if user.is_authenticated and user.is_active else None
    return account is not None and str(account.github_id) == settings.ADMIN_GITHUB_ID


@never_cache
@require_GET
def banner(request):
    text = SiteBanner.visible_text()
    stamp = content_tag(text)
    if request.headers.get("X-Banner") == stamp:
        return HttpResponse(status=204)
    response = JsonResponse({"text": text}, json_dumps_params={"ensure_ascii": False})
    response["X-Banner"] = stamp
    return response


@never_cache
@require_http_methods(["GET", "POST"])
def administration(request):
    if not is_administrator(request.user):
        raise PermissionDenied
    project = selected_project(request)
    limit = SiteBanner.NOTICE_LENGTH
    current = SiteBanner.objects.filter(pk=1).first() or SiteBanner()
    drafts = current.text.splitlines() or [""]
    error, status = None, 200
    if request.method == "POST":
        action = request.POST.get("action")
        if action not in ("publish", "withdraw"):
            return HttpResponse(status=400)
        if action == "publish":
            lines = request.POST.getlist("text")
            drafts = [line.strip() for line in lines]
            if not 1 <= len(drafts) <= SiteBanner.MAX_NOTICES:
                return HttpResponse(status=400)
            for index, (raw, line) in enumerate(zip(lines, drafts, strict=True), 1):
                if not line or len(line) > limit or re.search(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]", raw):
                    error = message(
                        request,
                        f"第 {index} 条公告请输入 1 至 {limit} 个字，不能换行。",
                        f"Notice {index} must be one line of 1 to {limit} characters.",
                    )
                    status = 400
                    break
        if not error:
            with transaction.atomic():
                current, _ = SiteBanner.objects.select_for_update().get_or_create(pk=1)
                if request.POST.get("revision") != str(current.revision):
                    error = message(
                        request,
                        "横幅已在其他页面更新。请核对当前内容后再操作。",
                        "This banner changed in another tab. Review it before trying again.",
                    )
                    status = 409
                    drafts = current.text.splitlines() or [""]
                else:
                    if action == "publish":
                        current.text = "\n".join(drafts)
                    current.published = action == "publish"
                    current.revision += 1
                    current.save()
            if not error:
                return redirect(reverse("administration", query={"project": project.key, "saved": action}))
    return render(
        request,
        "administration.html",
        {
            "project": project,
            "banner": current,
            "drafts": drafts,
            "maximum": SiteBanner.MAX_NOTICES,
            "limit": limit,
            "error": error,
        },
        status=status,
    )


@never_cache
@require_GET
def openings(request):
    if not is_administrator(request.user):
        raise PermissionDenied
    project = selected_project(request)
    book = list(Opening.objects.filter(project=project.key, active=True).order_by("pk"))
    context = {"project": project, "book": book, "limit": 2 * len(book)}
    for item in book:
        item.percent = f"{100 * item.black_score:.2f}%"
    key = request.GET.get("id")
    if key is not None or book:
        index = next((i for i, item in enumerate(book) if key is None or item.pk == key), None)
        if index is None:
            raise Http404
        current = book[index]
        context.update(
            {
                "current": current,
                "number": index + 1,
                "previous": book[index - 1] if index else None,
                "following": book[index + 1] if index + 1 < len(book) else None,
                "white_next": len(current.moves) % 2,
            }
        )
    return render(request, "openings.html", context)


@login_required
@never_cache
@require_http_methods(["GET", "POST"])
def profile(request):
    project = selected_project(request)
    name_error = None
    if request.method == "POST":
        if "engine_name" not in request.POST:
            return HttpResponse(status=400)
        try:
            save_engine_name(request.user, project.key, request.POST["engine_name"].strip())
        except SubmissionError as exc:
            name_error = message(request, exc.zh, exc.en)
        else:
            return redirect(f"/profile/?project={project.key}&saved=1")
    account = getattr(request.user, "github", None)
    engine = account_engine(request.user, project.key) if account else None
    devices = SubmissionDevice.objects.filter(
        user=request.user, project__in=PROJECTS, approved_at__isnull=False, revoked=False
    ).order_by("-approved_at")
    return render(
        request,
        "profile.html",
        {
            "project": project,
            "name_error": name_error,
            "engine": engine,
            "devices": devices,
            "engine_name": request.POST["engine_name"] if name_error else getattr(engine, "name", None),
        },
    )


@login_required
@never_cache
@require_GET
def studio(request):
    project = selected_project(request)
    if not hasattr(request.user, "github"):
        raise PermissionDenied
    engine = account_engine(request.user, project.key)
    versions = (
        engine.versions.select_related("engine", "device").defer("sketch") if engine.pk else Version.objects.none()
    )
    pending, available_at = availability(engine)
    if versions.filter(status="passed", similarity_ready=False).exists():
        schedule_comparisons(project.key)
    approval = request.session.get("paired_device") if request.GET.get("access") else None
    paired = None
    if approval and approval != "denied":
        paired = SubmissionDevice.objects.filter(
            pk=approval,
            user=request.user,
            project=project.key,
            revoked=False,
        ).first()
    versions = Paginator(versions, 10).get_page(request.GET.get("page"))
    waiting_agent = (
        paired and not paired.last_used_at and paired.approved_at > timezone.now() - timedelta(minutes=10)
    )
    return render(
        request,
        "submission_update.html" if request.headers.get("X-Fragment") == "1" else "studio.html",
        {
            "waiting_agent": waiting_agent,
            "paired": paired,
            "denied": approval == "denied",
            "project": project,
            "engine": engine,
            "pending": pending,
            "available_at": available_at,
            "versions": versions,
            "page_numbers": list(
                versions.paginator.get_elided_page_range(versions.number, on_each_side=1, on_ends=1)
            ),
        },
    )


@login_required
@require_POST
def submit(request):
    key = request.POST.get("engine")
    if key and not re.fullmatch("[1-9][0-9]{0,17}", key):
        return JsonResponse({"error": message(request, "无效的引擎。", "Invalid engine.")}, status=400)
    try:
        version = enqueue(
            request.FILES.get("package"),
            user=request.user,
            engine_id=int(key) if key else None,
            project=request.POST.get("project", GOMOKU),
        )
    except SubmissionError as exc:
        response = JsonResponse({"error": message(request, exc.zh, exc.en)}, status=exc.status)
        if exc.retry_after:
            response["Retry-After"] = str(exc.retry_after)
        return response
    return JsonResponse({"id": version.pk}, status=201)


@login_required
@never_cache
@require_GET
def download(request, pk):
    v = get_object_or_404(Version.objects.select_related("engine"), pk=pk, engine__owner=request.user)
    suffix = v.label or f"submission-{v.pk}"
    try:
        source = v.package.open()
    except (OSError, ValueError):
        return HttpResponse(
            message(request, "暂时无法读取参赛包。", "Package temporarily unavailable."), status=503
        )
    return FileResponse(source, as_attachment=True, filename=f"{v.engine.name}-{suffix}.tar.gz")
