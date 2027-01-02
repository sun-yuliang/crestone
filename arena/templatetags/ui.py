import hashlib
from functools import lru_cache
from string import ascii_uppercase

from django import template
from django.conf import settings

from worker.gomoku import SIZE

from ..models import move_time
from ..projects import PROJECTS
from ..submissions import STATUS_MESSAGES

register = template.Library()


@lru_cache(maxsize=64)
def asset_version(path, modified):
    return hashlib.sha256(path.read_bytes()).hexdigest()[:16]


@register.simple_tag
def asset(name):
    # Templates supply a literal file name. Deploy assets with the Web processes.
    path = settings.BASE / "arena" / "static" / name
    version = asset_version(path, path.stat().st_mtime_ns if settings.DEBUG else None)
    return f"{settings.STATIC_URL}{name}?v={version}"


@register.filter
def point_name(point):
    """Translate a zero-based Gomocup Protocol point for display only."""
    x, y = point
    return f"{ascii_uppercase[x]}{SIZE - y}"


@register.filter
def notation(moves):
    return "".join(map(point_name, moves))


@register.inclusion_tag("board.html", takes_context=True)
def goban(context, moves=(), replay=False, broadcast=False, thumbnail=False):
    return {
        "en": context["en"],
        "moves": moves,
        "replay": replay,
        "columns": ascii_uppercase[:SIZE],
        "sides": ("black", "white"),
        "broadcast": broadcast,
        "thumbnail": thumbnail,
    }


@register.simple_tag(takes_context=True)
def project_name(context, key):
    project = PROJECTS[key]
    return project.en if context["en"] else project.zh


@register.simple_tag
def seats(game, selected=None):
    """The result badge always describes the player in the first column."""
    players = [
        {"v": game.black, "color": "black", "step_ms": move_time(game.black_ms, game.black_moves)},
        {"v": game.white, "color": "white", "step_ms": move_time(game.white_ms, game.white_moves)},
    ]
    if selected and game.white.engine_id == selected.pk:
        players.reverse()
    for player in players:
        player["outcome"] = "draw" if game.result == "draw" else "win" if game.result == player["color"] else "loss"
    return players


@register.simple_tag(takes_context=True)
def ending(context, reason):
    labels = {
        "five": ("连成五子", "Five in a row"),
        "full": ("棋盘已满", "Board full"),
        "timeout": ("超时", "Time expired"),
        "illegal": ("非法落子", "Illegal move"),
        "protocol": ("协议错误", "Protocol error"),
        "crash": ("程序异常退出", "Engine exited"),
        "memory": ("超出内存限制", "Memory limit exceeded"),
        "passed": ("通过", "Passed"),
    }
    return labels[reason][int(context["en"])]


@register.filter
def handle(user):
    account = getattr(user, "github", None)
    return account.login if account else user.username


@register.simple_tag(takes_context=True)
def t(context, zh, en):
    return en if context["en"] else zh


@register.simple_tag(takes_context=True)
def report(context, status):
    return STATUS_MESSAGES[status][int(context["en"])]
