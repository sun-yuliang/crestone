"""GitHub's web application flow. Keep only the public login and immutable user ID."""

import base64
import hashlib
import json
import re
import secrets
import time
from http.client import HTTPException, HTTPSConnection
from urllib.parse import urlencode

from django.conf import settings
from django.contrib import auth
from django.contrib.auth.models import User
from django.db import IntegrityError, transaction
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST

from .models import GitHubAccount


def destination(path):
    if path.startswith("/") and url_has_allowed_host_and_scheme(path, allowed_hosts=set()):
        return path
    return reverse("studio")


def account_page(request, target=""):
    return render(
        request,
        "account.html",
        {
            "target": destination(target),
            "error": request.session.pop("github_error", None),
            "configured": bool(settings.GITHUB_CLIENT_ID and settings.GITHUB_CLIENT_SECRET),
        },
    )


@never_cache
@require_GET
def login(request):
    if request.user.is_authenticated:
        return redirect("studio")
    return account_page(request, target=request.GET.get("next", ""))


@never_cache
@require_POST
def start(request):
    if request.user.is_authenticated:
        return redirect("studio")
    if not (settings.GITHUB_CLIENT_ID and settings.GITHUB_CLIENT_SECRET):
        return account_page(request)
    state = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
    callback = request.build_absolute_uri(reverse("github_callback"))
    request.session["github_flow"] = {
        "state": state,
        "verifier": verifier,
        "started": time.time(),
        "callback": callback,
        "target": destination(request.POST.get("next", "")),
    }
    params = urlencode(
        {
            "client_id": settings.GITHUB_CLIENT_ID,
            "redirect_uri": callback,
            "state": state,
            "code_challenge": challenge.decode().rstrip("="),
            "code_challenge_method": "S256",
        }
    )
    return redirect("https://github.com/login/oauth/authorize?" + params)


def github_json(host, path, *, data=None, token=None):
    # Use fixed HTTPS origins and never forward tokens through redirects.
    headers = {"Accept": "application/json", "User-Agent": "Crestone-Arena"}
    body = None
    if data:
        headers["Content-Type"] = "application/x-www-form-urlencoded"
        body = urlencode(data)
    if token:
        headers["Authorization"] = f"Bearer {token}"
    connection = HTTPSConnection(host, timeout=10)
    try:
        connection.request("POST" if body else "GET", path, body, headers)
        response = connection.getresponse()
        if response.status != 200:
            raise ValueError("GitHub request failed")
        result = json.loads(response.read(65536))
        if isinstance(result, dict):
            return result
        raise ValueError("Invalid GitHub response")
    finally:
        connection.close()


def identify(code, flow):
    result = github_json(
        "github.com",
        "/login/oauth/access_token",
        data={
            "client_id": settings.GITHUB_CLIENT_ID,
            "client_secret": settings.GITHUB_CLIENT_SECRET,
            "redirect_uri": flow["callback"],
            "code": code,
            "code_verifier": flow["verifier"],
        },
    )
    token = result.get("access_token")
    if not token or not isinstance(token, str):
        raise ValueError("No GitHub access token")
    profile = github_json("api.github.com", "/user", token=token)
    uid, login = profile.get("id"), profile.get("login")
    if (
        type(uid) is not int
        or not 0 < uid < 2**63
        or not isinstance(login, str)
        or not re.fullmatch(r"[a-zA-Z0-9_-]{1,39}", login)
    ):
        raise ValueError("Invalid GitHub identity")
    return uid, login


@transaction.atomic
def account_for(uid, login):
    account = GitHubAccount.objects.select_related("user").filter(pk=uid).first()
    if not account:
        # Local usernames and reused GitHub handles never prove ownership.
        user = User.objects.create_user(username=f"github.{uid}")
        GitHubAccount.objects.create(user=user, github_id=uid, login=login)
        return user
    if account.login != login:
        account.login = login
        account.save(update_fields=["login"])
    return account.user


def failed_login(request, error, target=""):
    # Leave the callback URL before rendering a page or fetching assets.
    request.session["github_error"] = error
    return redirect(reverse("login") + "?" + urlencode({"next": destination(target)}))


@never_cache
@require_GET
def callback(request):
    flow = request.session.pop("github_flow", None)
    state = request.GET.get("state", "").encode()
    if not flow or not secrets.compare_digest(flow["state"].encode(), state) or time.time() - flow["started"] > 600:
        return failed_login(request, "expired")
    code = request.GET.get("code")
    if not code or "error" in request.GET:
        return failed_login(request, "cancelled", flow["target"])
    try:
        user = account_for(*identify(code, flow))
    except (OSError, HTTPException, ValueError, IntegrityError):
        return failed_login(request, "failed", flow["target"])
    if not user.is_active:
        return failed_login(request, "disabled")
    auth.login(request, user)
    return redirect(flow["target"])
