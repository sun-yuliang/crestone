import json
import re
import secrets
import shutil
from functools import wraps

from django.conf import settings
from django.http import FileResponse, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_POST

from .ladder import claim, settle
from .models import Job, Runtime, Version
from .projects import GOMOKU, PROJECTS
from .similarity import schedule_comparisons


def worker_only(view):
    @csrf_exempt
    @never_cache
    @wraps(view)
    def protected(request, *args, **kwargs):
        auth = request.headers.get("Authorization", "")
        if not settings.WORKER_TOKEN or not secrets.compare_digest(
            auth.encode(), f"Bearer {settings.WORKER_TOKEN}".encode()
        ):
            return HttpResponse(status=403)
        return view(request, *args, **kwargs)

    return protected


def assignment(slot, *, project, resume=False):
    # The database shares the volume with private packages in the single-Web deployment.
    if slot:
        try:
            if shutil.disk_usage(settings.MEDIA_ROOT).free < 4 << 30:
                return HttpResponse(status=204)
        except OSError:
            return HttpResponse(status=204)
    elif not Job.objects.filter(finished=None, second=None, first__engine__project=project).exists():
        # A concurrent upload remains queued for the next poll. Always use the
        # locked claim path when an unfinished validation is present.
        return HttpResponse(status=204)
    job = claim(slot, resume=resume, project=project)
    if not job:
        return HttpResponse(status=204)
    versions = [v for v in [job.first_id, job.second_id] if v]
    packages = list(Version.objects.filter(pk__in=versions).values_list("pk", "created", "fingerprint"))
    payload = {
        "id": job.pk,
        "lease": str(job.lease),
        "project": project,
        "versions": versions,
        "cache_keys": {str(pk): digest or created.isoformat() for pk, created, digest in packages},
    }
    if job.second_id:
        previous_white = job.game_set.values_list("white_id", flat=True).first()
        payload.update(
            opening_id=job.opening_id,
            opening=job.opening.moves,
            black=previous_white or job.first_id,
        )
    return JsonResponse(payload, json_dumps_params={"separators": (",", ":")})


@worker_only
@require_POST
def take(request):
    try:
        data = json.loads(request.body)
    except ValueError:
        return HttpResponse(status=400)
    slot = data.get("slot") if isinstance(data, dict) else None
    if type(slot) is not int or not 0 <= slot <= 32767:
        return HttpResponse(status=400)
    if type(data.get("protocol")) is not int or data["protocol"] != 5:
        return HttpResponse(status=400)
    project = data.get("project", GOMOKU)
    if not isinstance(project, str) or project not in PROJECTS:
        return HttpResponse(status=400)
    details = data.get("runtime")
    if (
        not slot
        and isinstance(details, list)
        and len(details) in (5, 6)
        and all(isinstance(v, str) and re.fullmatch(r"[a-zA-Z0-9.+_ (),-]{0,120}", v) for v in details)
    ):
        Runtime.objects.update_or_create(pk=1, defaults={"details": details})
        # Recover unfinished comparisons on upgrade or after a web restart.
        if Version.objects.filter(engine__project=project, status="passed", similarity_ready=False).exists():
            schedule_comparisons(project)
    return assignment(slot, project=project, resume=data.get("resume") is True)


@worker_only
@require_GET
def package(request, pk, version):
    job = get_object_or_404(Job, pk=pk, finished=None, expires__gt=timezone.now())
    if not job.lease or str(job.lease) != request.headers.get("X-Lease"):
        return HttpResponse(status=409)
    if version not in (job.first_id, job.second_id):
        return HttpResponse(status=403)
    source = get_object_or_404(Version.objects.only("package"), pk=version)
    try:
        package = source.package.open()
    except (OSError, ValueError):
        return HttpResponse(status=503)
    return package_response(package)


def package_response(source):
    response = FileResponse(source, as_attachment=True, filename="engine.tar.gz")
    response.block_size = 256 << 10
    return response


@worker_only
@require_POST
def result(request, pk):
    try:
        data = json.loads(request.body)
        if not isinstance(data, dict):
            return HttpResponse(status=400)
    except ValueError:
        return HttpResponse(status=400)
    response = HttpResponse()

    def activated(retired):
        # Delivered only after the publication transaction commits. Zero wakes
        # idle slots when an engine enters the ladder for the first time.
        response["X-Retired-Version"] = str(retired)

    status = settle(pk, request.headers.get("X-Lease"), data, activated=activated)
    if status != 200:
        return HttpResponse(status=status)
    if data.get("refill") is not True:
        return response
    # Commit before requesting a fresh lease. A refill failure must never
    # roll back an acknowledged leg or invert the scheduler's lock order.
    slot, project = Job.objects.values_list("slot", "first__engine__project").get(pk=pk)
    return assignment(slot, project=project) if slot else response


@worker_only
@require_POST
def leases(request):
    """Check the worker's active matches in one read, without sending board positions."""
    try:
        tokens = json.loads(request.body)
    except ValueError:
        return HttpResponse(status=400)
    if not isinstance(tokens, list) or not all(isinstance(t, str) for t in tokens):
        return HttpResponse(status=400)
    current = Job.objects.filter(slot__gt=0, finished=None, lease__isnull=False, expires__gt=timezone.now())
    valid = {str(lease) for lease in current.values_list("lease", flat=True)}
    return JsonResponse({"revoked": [i for i, token in enumerate(tokens) if token not in valid]})
