"""Pair a local client once. Its access is restricted to competition submissions."""

import hashlib
import re
import secrets
from datetime import timedelta
from math import ceil

from django.contrib.auth.decorators import login_required
from django.core.exceptions import (
    PermissionDenied,
    RequestDataTooBig,
    TooManyFieldsSent,
    TooManyFilesSent,
)
from django.db import transaction
from django.http import JsonResponse
from django.http.multipartparser import MultiPartParserError
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.crypto import salted_hmac
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.debug import sensitive_post_parameters, sensitive_variables
from django.views.decorators.http import require_http_methods, require_POST

from .models import AccessWindow, SubmissionDevice
from .projects import PROJECTS
from .submissions import (
    STATUS_MESSAGES,
    SubmissionError,
    account_engine,
    availability,
    enqueue,
    locked_account,
)

PAIRING_WINDOW = timedelta(minutes=10)


def digest(secret):
    return hashlib.sha256(secret.encode("ascii")).hexdigest()


def error(code, message, status, retry_after=None):
    response = JsonResponse({"error": code, "message": message}, status=status)
    if status == 401:
        response["WWW-Authenticate"] = 'Device realm="Crestone"'
    if retry_after:
        response["Retry-After"] = str(retry_after)
    return response


@transaction.atomic
def pairing_limited(request):
    # The trusted front proxy overwrites X-Forwarded-For with the client address.
    address = request.headers.get("X-Forwarded-For") or request.META.get("REMOTE_ADDR", "")
    key = salted_hmac("device", address, algorithm="sha256").hexdigest()
    now = timezone.now()
    AccessWindow.objects.filter(expires__lte=now).delete()
    window, _ = AccessWindow.objects.select_for_update().get_or_create(
        pk=key, defaults={"expires": now + PAIRING_WINDOW}
    )
    if window.attempts >= 30:
        return True
    window.attempts += 1
    window.save(update_fields=["attempts"])
    return False


def pending_pairing(request, device):
    return {
        "authorized": False,
        "verification_url": request.build_absolute_uri(reverse("approve", args=[device.pk])),
    }


@csrf_exempt
@never_cache
@require_POST
@sensitive_variables()
@sensitive_post_parameters("device_name")
def start(request):
    # A browser session alone cannot pair a client. Only the confirmation POST can.
    if pairing_limited(request):
        return error("rate_limit", "Wait before starting another request.", 429, 600)
    project = request.POST.get("project")
    platform = request.POST.get("platform", "Agent")
    if project not in PROJECTS or platform not in {
        "Windows",
        "Windows 10",
        "Windows 11",
        "macOS",
        "Linux",
        "Agent",
    }:
        return error("invalid_device", "Choose a supported competition and platform.", 400)
    # This is a private display hint, never proof of ownership or a device identifier.
    name = request.POST.get("device_name", "").strip()
    if not re.fullmatch(r"[\w][\w -]{0,25}", name):
        name = ""
    SubmissionDevice.objects.filter(user=None, created__lte=timezone.now() - PAIRING_WINDOW).delete()
    secret = secrets.token_urlsafe(32)
    device = SubmissionDevice.objects.create(
        project=project, digest=digest(secret), name=f"{name} · {platform}" if name else platform
    )
    return JsonResponse({**pending_pairing(request, device), "credential": secret}, status=201)


@login_required
@never_cache
@require_http_methods(["GET", "POST"])
@transaction.atomic
def approve(request, pk):
    user = locked_account(request.user)
    device = (
        SubmissionDevice.objects.select_for_update()
        .filter(pk=pk, user=None, revoked=False, created__gt=timezone.now() - PAIRING_WINDOW, project__in=PROJECTS)
        .first()
    )
    if not device:
        return render(request, "approve.html", {"expired": True}, status=404)
    engine = account_engine(user, device.project)
    if request.method == "POST":
        if request.POST.get("decision") == "deny":
            device.revoked = True
        elif (
            request.POST.get("decision") == "approve"
            and request.POST.get("owner") == str(user.pk)
            and request.POST.get("target") == engine.name
        ):
            device.user = user
            device.approved_at = timezone.now()
        else:
            return render(request, "approve.html", {"changed": True}, status=409)
        device.save()
        request.session["paired_device"] = str(device.pk) if device.user_id else "denied"
        return redirect(reverse("studio", query={"project": device.project, "access": "result"}))
    return render(
        request, "approve.html", {"device": device, "engine": engine, "project": PROJECTS[device.project]}
    )


@login_required
@require_POST
def revoke(request, pk):
    device = get_object_or_404(SubmissionDevice, pk=pk, user=request.user, revoked=False)
    device.revoked = True
    device.save(update_fields=["revoked"])
    return redirect(reverse("profile", query={"project": device.project, "revoked": 1}, fragment="devices"))


def unauthorized():
    return error("unauthorized", "Device pairing expired, declined or revoked.", 401)


@sensitive_variables()
def authenticate(request):
    match = re.fullmatch(r"(?i:Device) ([A-Za-z0-9_-]{43})", request.headers.get("Authorization", ""))
    if not match:
        return
    device = (
        SubmissionDevice.objects.select_related("user__github")
        .filter(
            digest=digest(match[1]),
            project__in=PROJECTS,
            revoked=False,
        )
        .first()
    )
    if device and (device.approved_at or device.created > timezone.now() - PAIRING_WINDOW):
        return device


def describe(version):
    return {
        "id": version.pk,
        "project": version.engine.project,
        "engine": version.engine.name,
        "engine_id": version.engine_id,
        "status": version.status,
        "stage": version.stage,
        "play_check": version.play_check,
        "message": STATUS_MESSAGES[version.status][1],
        "version": version.label,
        "active": version.engine.active_id == version.pk,
        "similar": version.similar,
        "created_at": version.created.isoformat(),
    }


def access(device):
    engine = account_engine(device.user, device.project)
    pending, until = availability(engine)
    return {
        "authorized": True,
        "project": device.project,
        "engine": engine.name,
        "engine_id": engine.pk,
        "can_submit": not (pending or until),
        "pending": pending,
        "retry_after": max(0, ceil((until - timezone.now()).total_seconds())) if until else 0,
    }


def upload(device, package):
    try:
        version = enqueue(package, user=device.user, project=device.project, device=device)
    except SubmissionError as exc:
        return error(
            "cooldown" if exc.status == 429 else "submission_rejected", exc.en, exc.status, exc.retry_after
        )
    except PermissionDenied:
        return unauthorized()
    response = JsonResponse(describe(version), status=201)
    response["Location"] = reverse("agent_submission", args=[version.pk])
    return response


@csrf_exempt
@never_cache
def submissions(request, pk=None):
    if request.method not in (("GET",) if pk is not None else ("GET", "POST")):
        return error("method_not_allowed", "Unsupported method.", 405)
    device = authenticate(request)
    if not device:
        return unauthorized()
    if not device.approved_at:
        if request.method == "GET" and pk is None:
            return JsonResponse(pending_pairing(request, device), status=202)
        return error("pending", "Approve this device on the website first.", 403)
    if not device.user_id or not device.user.is_active or not hasattr(device.user, "github"):
        return unauthorized()
    if request.method == "GET":
        if pk is None:
            return JsonResponse(access(device))
        version = device.submissions.select_related("engine").defer("sketch").filter(pk=pk).first()
        if not version:
            return error("not_found", "No such submission.", 404)
        return JsonResponse(describe(version))

    if request.content_type != "multipart/form-data":
        return error("invalid_format", "Use multipart/form-data.", 400)
    try:
        files = request.FILES
    except (MultiPartParserError, RequestDataTooBig, TooManyFieldsSent, TooManyFilesSent):
        return error("invalid_format", "Supply a multipart form with one package and project.", 400)
    if set(files) != {"package"} or len(files.getlist("package")) != 1:
        return error("invalid_package", "Supply one .tar.gz file in the package field.", 400)
    if set(request.POST) != {"project"} or request.POST.getlist("project") != [device.project]:
        return error("invalid_project", "Supply only the approved project and package.", 400)
    return upload(device, files["package"])
