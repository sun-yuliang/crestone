"""Competition identifiers are stable across languages and user sessions."""

import re
from dataclasses import dataclass

from django.db import connection
from django.http import Http404


@dataclass(frozen=True)
class Project:
    key: str
    zh: str
    en: str


GOMOKU = "gomoku-freestyle"
PROJECTS = {
    GOMOKU: Project(GOMOKU, "五子棋 · 无禁", "Gomoku · Freestyle"),
}


def lock_competition(project):
    # Lock before reading the active roster or book. Row locks alone miss a first
    # publication or a new position committed while waiting for another row.
    # SQLite transactions already use BEGIN IMMEDIATE.
    if connection.vendor == "postgresql":
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_xact_lock(hashtext('arena.ladder'), hashtext(%s))", [project])


def selected_project(request):
    key = request.GET.get("project", GOMOKU)
    if key not in PROJECTS:
        raise Http404
    return PROJECTS[key]


def public_id(request, key):
    value = request.GET.get(key)
    if not value or not re.fullmatch(r"[1-9][0-9]{0,18}", value) or int(value) >= 2**63:
        raise Http404
    return int(value)
