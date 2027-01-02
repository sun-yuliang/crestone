"""Schedule static extraction after publication. HTTP readers never extract artifacts."""

import logging
import subprocess
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from functools import partial
from threading import Lock

from django.core.paginator import Paginator
from django.db import connection, connections, transaction
from django.db.models import F, FloatField, OuterRef, Q, Subquery, Value
from django.db.models.functions import Coalesce, Greatest

from .detection import HIGH_PERCENT, REVIEW_PERCENT, REVISION
from .detection.index import complete, persist, refresh_flags, valid_pairs
from .detection.process import scan
from .models import StaticProfile, Version

LIMIT = 3
executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="similarity")
queued = set()
lock = Lock()
worker_lock = Lock()
logger = logging.getLogger(__name__)


@contextmanager
def exclusive(project):
    # A session lock, never a transaction spanning static analysis or blocking matches.
    with worker_lock:
        pg = connection.vendor == "postgresql"
        if pg:
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_advisory_lock(hashtext('arena.similarity'), hashtext(%s))", [project])
        try:
            yield
        finally:
            if pg:
                with connection.cursor() as cursor:
                    cursor.execute(
                        "SELECT pg_advisory_unlock(hashtext('arena.similarity'), hashtext(%s))", [project]
                    )


def pending_versions(project, retry=False):
    due = (
        Q(similarity_ready=False)
        | Q(profile=None)
        | ~Q(profile__revision=REVISION)
        | ~Q(profile__source=F("fingerprint"))
        | Q(profile__complete=False)
    )
    if retry:
        due |= Q(profile__state="failed") | Q(profile__code_state="failed") | Q(profile__weights_state="failed")
    return Version.objects.filter(due, engine__project=project, status="passed")


def backfill(project, *, retry=False):
    written = 0
    for profile in StaticProfile.objects.filter(project=project, version=None, revision=REVISION, complete=False):
        written += complete(profile)
    versions = (
        pending_versions(project, retry)
        .select_related("engine__owner__github", "profile")
        .defer("profile__features", "sketch")
        .order_by("id")
    )
    for v in versions.iterator(chunk_size=32):
        old = getattr(v, "profile", None)
        if (
            old
            and old.revision == REVISION
            and old.source == v.fingerprint
            and not (retry and "failed" in (old.state, old.code_state, old.weights_state))
        ):
            if not old.complete:
                written += complete(old)
            else:
                # A rollback and re-upgrade can invalidate flags while leaving
                # the current revision's profiles and comparisons intact.
                with transaction.atomic():
                    refresh_flags(project, {old.pk})
                    Version.objects.filter(pk=v.pk).update(similarity_ready=True)
            continue
        try:
            if not v.package:
                raise ValueError("No package")
            with v.package.open("rb") as package:
                features = scan(package=package)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            logger.warning("Static scan failed for release %s (%s)", v.pk, type(exc).__name__)
            features = None
        author = f"github:{v.engine.owner.github.pk}" if v.engine.owner_id else "official"
        profile = persist(project=project, version=v, features=features, author=author, source=v.fingerprint)
        written += complete(profile)
    return written


def run(project):
    with lock:
        queued.discard(project)
    try:
        with exclusive(project):
            backfill(project)
    except Exception:
        logger.exception("Similarity indexing interrupted")
    finally:
        connections.close_all()


def enqueue(project):
    with lock:
        if project not in queued:
            queued.add(project)
            executor.submit(run, project)


def schedule_comparisons(project):
    transaction.on_commit(partial(enqueue, project), robust=True)


def percentage(score):
    return None if score is None else 100 * score


SIGNALS = {
    "sequence": ("归一化指令序列", "Normalized sequences"),
    "function": ("函数指纹", "Function fingerprints"),
    "graph": ("控制流图邻域", "Control-flow neighbourhoods"),
    "call": ("调用关系", "Call edges"),
    "wide": ("长整数常量", "Wide numeric constants"),
    "constant": ("特征常量", "Characteristic constants"),
    "chunk": ("代码块", "Code chunks"),
    "literal": ("指令引用的常量", "Referenced literals"),
    "co_ref": ("函数内共同引用", "In-function co-references"),
}


def match(peer, pair, component="score"):
    score = getattr(pair, component)
    evidence = pair.evidence["code"]
    stats = evidence.get("stats", {})
    return {
        "signals": [
            dict(zh=zh, en=en, **stats[k]) for k, (zh, en) in SIGNALS.items() if stats.get(k, {}).get("samples")
        ],
        "contextual": percentage(evidence.get("contextual")),
        "rebuild": percentage(evidence.get("rebuild")),
        "literal": percentage(evidence.get("literal")),
        "overall": percentage(evidence.get("overall")),
        "core": percentage(evidence.get("core")),
        "peer": peer,
        "score": percentage(score),
        "component": component,
        "leading": "both" if pair.code == pair.weights else "code" if pair.score == pair.code else "weights",
        "code": percentage(pair.code),
        "weights": percentage(pair.weights),
        "evidence": pair.evidence,
        "review": score > REVIEW_PERCENT / 100,
        "high": score > HIGH_PERCENT / 100,
    }


def results(project, query, page=None, component="score"):
    # Only resolve peers and evidence for the current page. Ranking uses the
    # selected unrounded score on either side of the unordered pair.
    key = project.key
    if component not in ("score", "code", "weights"):
        component = "score"
    valid = valid_pairs(key)
    saved = valid.filter(**{f"{component}__isnull": False})

    def highest(side):
        top = saved.filter(**{side: OuterRef("profile__pk")}).order_by(f"-{component}").values(component)[:1]
        return Coalesce(Subquery(top, output_field=FloatField()), Value(-1.0))

    current = (
        Version.objects.filter(engine__project=key, engine__active_id=F("pk"), status="passed")
        .select_related("engine__owner__github", "profile")
        .defer("profile__features", "sketch")
        .annotate(best=Greatest(highest("first_id"), highest("second_id")))
        .order_by("-best", "-pk")
    )
    if query:
        needle = query.casefold().removeprefix("@")
        # SQLite's LIKE does not case-fold non-ASCII usernames.
        current = [
            v
            for v in current
            if needle
            in f"{v.engine.name} {v.label or ''} {v.engine.owner.github.login if v.engine.owner_id else '官方 Official'}".casefold()
        ]
    rows = Paginator(current, 10).get_page(page)
    selected = {}
    for v in rows:
        profile = getattr(v, "profile", None)
        ready = (
            v.similarity_ready
            and profile
            and profile.complete
            and profile.revision == REVISION
            and profile.source == v.fingerprint
        )
        v.pending = not ready
        v.scan_state = profile.state if ready else "pending"
        if ready and component != "score":
            v.scan_state = getattr(profile, f"{component}_state")
        v.matches = []
        if ready and v.scan_state == "ready":
            selected[profile.pk] = v

    seen = set()
    pairs = (
        saved.filter(Q(first_id__in=selected) | Q(second_id__in=selected))
        .select_related(
            "first__version__engine__owner__github",
            "second__version__engine__owner__github",
        )
        .defer("first__features", "second__features", "first__version__sketch", "second__version__sketch")
    )
    remaining = len(selected)
    for pair in pairs.order_by(f"-{component}", "-id").iterator(chunk_size=64):
        for subject, peer in ((pair.first, pair.second), (pair.second, pair.first)):
            v = selected.get(subject.pk)
            if not v or len(v.matches) == LIMIT:
                continue
            engine = peer.version.engine_id if peer.version_id else peer.reference.casefold()
            if (subject.pk, engine) in seen or engine == v.engine_id:
                continue
            seen.add((subject.pk, engine))
            v.matches.append(match(peer, pair, component))
            if len(v.matches) == LIMIT:
                remaining -= 1
        # No later row can displace a match in a full, score-ordered list.
        if remaining == 0:
            break

    # An abstention is different from a profile with no candidate in the index.
    missing = {pk for pk, v in selected.items() if not v.matches}
    if missing:
        unscored = valid.filter(Q(first_id__in=missing) | Q(second_id__in=missing))
        for left, right in unscored.values_list("first_id", "second_id").iterator():
            for pk in (left, right):
                if pk in missing:
                    selected[pk].scan_state = "empty"

    checking = pending_versions(key).exists()
    if checking:
        schedule_comparisons(key)
    return rows, checking
