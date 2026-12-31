"""Incremental candidate selection. A complete profile is immutable within a revision."""

import hashlib

from django.db import transaction
from django.db.models import Count, F, Q

from arena.models import Comparison, Posting, StaticProfile, Version
from worker.fairness import content_digest

from . import CANDIDATES, REVIEW_PERCENT, REVISION
from .codec import decode, encode
from .layers import anchors


def terms(features):
    code, weights = features.get("code"), features.get("weights")
    if code:
        for digest in {code["digest"], *code.get("modules", ())}:
            yield "exact_code", digest
        # The compact prefixes are only for retrieval. Verification uses all 64 bits.
        for key, tag, size in (
            ("sequence", "s", 96),
            ("chunk", "b", 32),
            ("graph", "g", 48),
            ("function", "f", 24),
            ("call", "c", 16),
            ("literal", "l", 48),
            ("co_ref", "r", 48),
            ("wide", "w", 16),
            ("root", "m", 32),
            ("root_ref", "a", 24),
        ):
            for value in code.get(key, [])[:size]:
                yield "code", f"{tag}{value & 0xFFFFFFFFFFFF:x}"
        if code.get("functions"):
            for value in (code.get("probe") or code.get("sequence", []))[:32]:
                yield "code", f"p{value & 0xFFFFFFFFFFFF:x}"
    if weights:
        for digest in weights["digests"]:
            yield "exact_weight", digest
        for value in weights["chunk"][:64]:
            yield "weights", f"b{value:x}"
        for name, tag in (("layer", "t"), ("channel", "u"), ("coarse", "q")):
            for value in anchors(weights.get(name, []), name, weights.get(name + "_groups", ())):
                yield "weights", f"{tag}{value:x}"
        # Disjoint projections give slightly perturbed numbers a second chance.
        for shift in (0, 32):
            values = {(n >> shift) & 0xFFFFFFFF for n in weights["number"]}
            for value in sorted(values)[:80]:
                yield "weights", f"n{shift}:{value:x}"


def unpack(profile):
    return decode(profile.features)


def candidates(profile, limit=None):
    peers = (
        Posting.objects.filter(
            profile__project=profile.project,
            profile__revision=REVISION,
            profile__complete=True,
            profile__state="ready",
        )
        .filter(
            Q(profile__version=None)
            | Q(profile__version__status="passed", profile__source=F("profile__version__fingerprint"))
        )
        .exclude(profile__author=profile.author)
        .exclude(profile=profile)
    )
    if not profile.version_id:
        peers = peers.filter(profile__version__isnull=False)
    own = Posting.objects.filter(profile=profile)
    found = set()
    for kind in ("exact_code", "exact_weight", "code", "weights"):
        query = peers.filter(kind=kind, term__in=own.filter(kind=kind).values("term"))
        if kind.startswith("exact"):
            found.update(query.values_list("profile_id", flat=True))
        else:
            exact = "exact_code" if kind == "code" else "exact_weight"
            identical = Posting.objects.filter(kind=exact, term__in=own.filter(kind=exact).values("term"))
            ranked = (
                query.exclude(profile_id__in=identical.values("profile_id"))
                .values("profile_id")
                .annotate(hits=Count("*"))
                .order_by("-hits", "-profile_id")
            )
            if limit is not None:
                # Hard cutoffs are exposed for recall experiments only.
                found.update(ranked.values_list("profile_id", flat=True)[:limit])
                continue
            # Keep corroborated matches even if one prolific family fills the
            # weak-candidate budget. A lone shape/constant cannot nominate a model.
            support = (
                (
                    Q(term__startswith="n")
                    | Q(term__startswith="t")
                    | Q(term__startswith="u")
                    | Q(term__startswith="q")
                )
                if kind == "weights"
                else (
                    Q(term__startswith="r")
                    | Q(term__startswith="p")
                    | Q(term__startswith="m")
                    | Q(term__startswith="a")
                )
            )
            ranked = ranked.annotate(support=Count("id", filter=support))
            if kind == "code":
                ranked = ranked.filter(hits__gte=2)
            else:
                # A single short channel projection is too common in a same-shape gallery.
                ranked = ranked.annotate(non_channel=Count("id", filter=~Q(term__startswith="u"))).filter(
                    Q(hits__gte=2) | Q(non_channel__gte=1)
                )
            for rank, (pk, hits, supporting_hits) in enumerate(
                ranked.values_list("profile_id", "hits", "support").iterator(chunk_size=128)
            ):
                if rank >= CANDIDATES and hits < 8:
                    break
                if rank < CANDIDATES or supporting_hits >= 8:
                    found.add(pk)
    return found


def valid_pairs(project):
    return (
        Comparison.objects.filter(
            first__project=project,
            second__project=project,
            first__complete=True,
            second__complete=True,
            first__revision=REVISION,
            second__revision=REVISION,
            first__state="ready",
            second__state="ready",
        )
        .filter(
            Q(first__version=None)
            | Q(first__version__status="passed", first__source=F("first__version__fingerprint"))
        )
        .filter(
            Q(second__version=None)
            | Q(second__version__status="passed", second__source=F("second__version__fingerprint"))
        )
        .exclude(first__author=F("second__author"))
    )


def compare(left, right):
    from .code import compare_code
    from .weights import compare_weights

    code, program = compare_code(left["code"], right["code"])
    weights, model = compare_weights(left["weights"], right["weights"])
    failures = set(left.get("failures", ())) | set(right.get("failures", ()))
    if "code" in failures:
        program["failed"] = True
    if "weights" in failures:
        model["failed"] = True
    score = max((x for x in (code, weights) if x is not None), default=None)
    return {
        "code": code,
        "weights": weights,
        "score": score,
        "evidence": {"revision": REVISION, "code": program, "weights": model},
    }


def refresh_flags(project, profiles):
    if not profiles:
        return
    flagged = valid_pairs(project).filter(score__gt=REVIEW_PERCENT / 100)
    affected = Version.objects.filter(profile__pk__in=profiles)
    suspicious = Q(profile__pk__in=flagged.filter(first_id__in=profiles).values("first_id")) | Q(
        profile__pk__in=flagged.filter(second_id__in=profiles).values("second_id")
    )
    affected.filter(suspicious, similar=False).update(similar=True)
    affected.filter(similar=True).exclude(suspicious).update(similar=False)


@transaction.atomic
def persist(*, project, author, source, features, version=None, reference="", label=""):
    def component_state(key):
        if features is None or key in features.get("failures", ()):
            return "failed"
        return "ready" if features.get(key) else "empty"

    code_state, weights_state = component_state("code"), component_state("weights")
    states = {code_state, weights_state}
    state = "ready" if "ready" in states else "failed" if "failed" in states else "empty"
    payload = encode(features)
    existing = StaticProfile.objects.filter(project=project, version=version)
    if version is None:
        existing = existing.filter(reference=reference, label=label)
    old = existing.first()
    if old:
        others = set()
        for a, b in Comparison.objects.filter(Q(first=old) | Q(second=old)).values_list("first_id", "second_id"):
            others.update((a, b))
        old.delete()
        refresh_flags(project, others)
    profile = StaticProfile.objects.create(
        project=project,
        version=version,
        author=author,
        revision=REVISION,
        reference=reference,
        label=label,
        source=source,
        features=payload,
        state=state,
        code_state=code_state,
        weights_state=weights_state,
    )
    if version:
        Version.objects.filter(pk=version.pk).update(similarity_ready=False, similar=False)
    Posting.objects.bulk_create(
        [Posting(profile=profile, kind=k, term=t) for k, t in terms(features or {})], batch_size=250
    )
    return profile


def save_pairs(profile, ids):
    """Bound the working set even when thousands of exact digests match."""
    if not ids:
        return 0
    payload = None
    written = 0
    ids = list(ids)
    for start in range(0, len(ids), 200):
        batch = set(ids[start : start + 200])
        saved = Comparison.objects.filter(
            Q(first=profile, second_id__in=batch) | Q(second=profile, first_id__in=batch)
        )
        for a, b in saved.values_list("first_id", "second_id"):
            batch.discard(b if a == profile.pk else a)
        if not batch:
            continue
        if payload is None:
            payload = unpack(profile)
        rows = []
        for peer in StaticProfile.objects.filter(pk__in=batch).only("features").iterator(chunk_size=4):
            a, b = sorted((peer.pk, profile.pk))
            rows.append(Comparison(first_id=a, second_id=b, **compare(payload, unpack(peer))))
        Comparison.objects.bulk_create(rows, batch_size=100)
        written += len(rows)
    return written


def complete(profile):
    if profile.complete:
        return 0
    ids = candidates(profile) if profile.state == "ready" else set()
    written = save_pairs(profile, ids)
    with transaction.atomic():
        StaticProfile.objects.filter(pk=profile.pk).update(complete=True)
        profile.complete = True
        refresh_flags(profile.project, ids | {profile.pk})
        if profile.version_id:
            Version.objects.filter(pk=profile.version_id).update(similarity_ready=True)
    return written


def repair(project, *, references_only=False):
    """Re-query the index after a late library import or a manual cache repair."""
    gallery = StaticProfile.objects.filter(project=project, revision=REVISION, complete=True, state="ready")
    releases = gallery.filter(version__status="passed", source=F("version__fingerprint")).defer("features")
    references = set(gallery.filter(version=None).values_list("pk", flat=True)) if references_only else None
    written = 0
    for profile in releases.iterator(chunk_size=64):
        ids = candidates(profile)
        if references is not None:
            ids.intersection_update(references)
        count = save_pairs(profile, ids)
        if count:
            refresh_flags(project, ids | {profile.pk})
        written += count
    return written


def source_key(paths):
    hashes = []
    for path in paths:
        with path.open("rb") as source:
            hashes.append(hashlib.file_digest(source, "sha256").digest())
    return content_digest(hashes)
