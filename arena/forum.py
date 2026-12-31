"""Project discussions. Serialize writes on the topic, including moderation."""

from datetime import timedelta

from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Count, Exists, F, OuterRef, Q, Subquery
from django.http import Http404, HttpResponseBadRequest
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from .models import AccessWindow, ForumPost, ForumReaction, GitHubAccount
from .projects import public_id, selected_project
from .views import english, is_administrator, message

CATEGORIES = {
    "general": ("综合讨论", "General"),
    "engines": ("引擎开发", "Engines"),
    "games": ("对局复盘", "Game analysis"),
    "feedback": ("平台反馈", "Feedback"),
}
REACTIONS = {
    "👍": ("赞", "Like"),
    "❤️": ("喜欢", "Love"),
    "😄": ("开心", "Smile"),
    "🎉": ("庆祝", "Celebrate"),
    "🤔": ("思考", "Thinking"),
    "🚀": ("加油", "Go for it"),
}
PAGE_SIZE = 20
TITLE_LIMIT = ForumPost._meta.get_field("title").max_length
BODY_LIMIT = ForumPost._meta.get_field("body").max_length


def context(request, project):
    return {
        "project": project,
        "categories": {key: label[english(request)] for key, label in CATEGORIES.items()},
        "title_limit": TITLE_LIMIT,
        "body_limit": BODY_LIMIT,
        "emojis": REACTIONS,
    }


def member(user):
    if not (user.is_authenticated and user.is_active and hasattr(user, "github")):
        raise PermissionDenied


def within_limit(user, action, maximum):
    # One row per account and action, shared by all web processes.
    now = timezone.now()
    window, _ = AccessWindow.objects.select_for_update().get_or_create(
        key=f"forum:{action}:{user.pk}", defaults={"expires": now + timedelta(minutes=1)}
    )
    if window.expires <= now:
        window.expires = now + timedelta(minutes=1)
        window.attempts = 0
    if window.attempts >= maximum:
        return False
    window.attempts += 1
    window.save()
    return True


def topics(project):
    return ForumPost.objects.filter(project=project.key, thread=None)


def list_url(project):
    return reverse("forum", query={"project": project.key})


def location(post):
    query = {"project": post.project}
    if post.thread_id:
        before = ForumPost.objects.filter(thread_id=post.thread_id, pk__lt=post.pk).count()
        query["page"] = before // PAGE_SIZE + 1
    return reverse("forum_topic", args=[post.thread_id or post.pk], query=query, fragment=f"post-{post.pk}")


@never_cache
@require_GET
def permalink(request, pk):
    post = get_object_or_404(ForumPost, project=selected_project(request).key, pk=pk)
    return redirect(location(post))


@never_cache
@require_GET
def index(request):
    project = selected_project(request)
    data = context(request, project)
    query = request.GET.get("q", "").replace("\x00", "").strip()[:100]
    category = request.GET.get("category", "")
    mine = request.GET.get("mine") == "1" and request.user.is_authenticated
    threads = topics(project)
    replies = ForumPost.objects.filter(thread_id=OuterRef("pk"))
    if category:
        if category not in CATEGORIES:
            raise Http404
        threads = threads.filter(category=category)
    if mine:
        threads = threads.filter(Q(author=request.user) | Exists(replies.filter(author=request.user)))
    if query:
        match = Q(body__icontains=query) | Q(author__github__login__icontains=query)
        threads = threads.filter(Q(title__icontains=query) | match | Exists(replies.filter(match)))
    threads = (
        threads.select_related("author__github")
        .annotate(
            reply_count=Count("replies"),
            latest=Subquery(replies.order_by("-pk").values("pk")[:1]),
        )
        .order_by(F("pinned_at").desc(nulls_last=True), "-activity", "-pk")
    )
    pages = Paginator(threads, PAGE_SIZE).get_page(request.GET.get("page"))
    for post in pages:
        post.label = data["categories"][post.category]
    data.update(pages=pages, query=query, category=category, mine=mine)
    return render(request, "forum.html", data)


def pin(user, topic):
    # All pins share one administrator. Serialize across topics and keep strict
    # ordering even when the clock repeats or moves backwards.
    GitHubAccount.objects.select_for_update().get(user=user)
    last = (
        ForumPost.objects.filter(project=topic.project, pinned_at__isnull=False)
        .order_by("-pinned_at")
        .values_list("pinned_at", flat=True)
        .first()
    )
    now = timezone.now()
    topic.pinned_at = last + timedelta(microseconds=1) if last and last >= now else now


@never_cache
@require_POST
@transaction.atomic
def moderate(request, pk):
    if not is_administrator(request.user):
        raise PermissionDenied
    project = selected_project(request)
    thread = get_object_or_404(topics(project).select_for_update(), pk=pk)
    action = request.POST.get("action")
    if action == "pin":
        if not thread.pinned_at:
            pin(request.user, thread)
    elif action == "unpin":
        thread.pinned_at = None
    elif action in ("lock", "unlock"):
        thread.locked = action == "lock"
    else:
        return HttpResponseBadRequest()
    thread.save(update_fields=["pinned_at", "locked"])
    if request.POST.get("back") == "list":
        return redirect(list_url(project))
    return redirect(location(thread))


def load_post(request, project, pk):
    posts = ForumPost.objects.filter(project=project.key)
    post = get_object_or_404(posts, pk=pk)
    threads = topics(project)
    if request.method == "POST":
        threads = threads.select_for_update()
    thread = get_object_or_404(threads, pk=post.thread_id or pk)
    # Re-read after taking the topic lock to see concurrent edits or deletion.
    return thread, thread if pk == thread.pk else get_object_or_404(posts, thread=thread, pk=pk)


def read_fields(request, data, *, root):
    body = request.POST.get("body", "").replace("\r\n", "\n").replace("\r", "\n").strip()
    data["body"] = body
    if root:
        title = request.POST.get("title", "").strip()
        category = request.POST.get("category", "")
        data.update(title=title, category=category)
        if category not in CATEGORIES or not title or len(title) > TITLE_LIMIT or len(title.splitlines()) != 1:
            return message(request, "请选择分类并填写单行标题。", "Choose a category and enter a one-line title.")
        if any(not c.isprintable() and not c.isspace() and c != "\u200d" for c in title):
            return message(request, "标题包含无效字符。", "Invalid character in title.")
    if not body or len(body) > BODY_LIMIT or any(ord(c) < 32 and c not in "\n\t" for c in body):
        return message(request, "请检查正文内容和长度。", "Check the text and its length.")
    return None


def save_post(request, data, thread, post, target=None):
    root = thread is None or post == thread
    if thread and thread.locked and not is_administrator(request.user):
        raise PermissionDenied
    if error := read_fields(request, data, root=root):
        return error, 400
    if post and request.POST.get("revision") != str(post.revision):
        return message(request, "内容已更新，请刷新后核对。", "This post changed. Reload before editing."), 409
    if not within_limit(request.user, "write", 12):
        return message(request, "发布过于频繁，请稍后再试。", "Too many posts. Try again in a minute."), 429
    now = timezone.now()
    if post:
        post.edited = now
        post.revision += 1
    else:
        duplicates = ForumPost.objects.filter(
            author=request.user,
            project=data["project"].key,
            thread=thread,
            reply_to=target,
            body=data["body"],
            title=data.get("title", ""),
            created__gte=now - timedelta(minutes=1),
        )
        if duplicates.exists():
            return message(request, "刚刚已经发布过相同内容。", "You just posted this."), 409
        post = ForumPost(
            project=data["project"].key,
            author=request.user,
            thread=thread,
            reply_to=target,
            created=now,
            activity=now,
        )
    post.body = data["body"]
    if root:
        post.title = data["title"]
        post.category = data["category"]
    if thread is None and data.get("pin"):
        pin(request.user, post)
    post.save()
    if thread and not post.edited:
        thread.activity = now
        thread.save(update_fields=["activity"])
    return post, 200


@never_cache
@require_http_methods(["GET", "POST"])
@transaction.atomic
def compose(request, pk=None):
    member(request.user)
    project = selected_project(request)
    data = context(request, project)
    thread = post = None
    if pk:
        thread, post = load_post(request, project, pk)
        if post.author_id != request.user.pk or thread.locked and not is_administrator(request.user):
            raise PermissionDenied
        data.update(title=post.title, body=post.body, category=post.category, cancel=location(post))
    else:
        data.update(category=request.GET.get("category", "general"), cancel=list_url(project))
    data.update(post=post, root=not post or post == thread, thread=thread)
    status = 200
    if request.method == "POST":
        data["pin"] = "pin" in request.POST
        if data["pin"] and (post or not is_administrator(request.user)):
            raise PermissionDenied
        result, status = save_post(request, data, thread, post)
        if status == 200:
            return redirect(location(result))
        data["error"] = result
    return render(request, "forum_compose.html", data, status=status)


@never_cache
@require_http_methods(["GET", "POST"])
@transaction.atomic
def remove(request, pk):
    member(request.user)
    project = selected_project(request)
    thread, post = load_post(request, project, pk)
    if not is_administrator(request.user) and (
        post.author_id != request.user.pk
        or thread.locked
        or (post == thread and (thread.pinned_at or thread.replies.exists()))
    ):
        raise PermissionDenied
    if request.method == "POST":
        if request.POST.get("revision") != str(post.revision):
            return render(
                request, "forum_delete.html", {"post": post, "stale": True, "cancel": location(post)}, status=409
            )
        root = post == thread
        post.delete()
        if root:
            return redirect(list_url(project))
        last = thread.replies.order_by("-pk").first()
        thread.activity = last.created if last else thread.created
        thread.save(update_fields=["activity"])
        return redirect(location(last or thread))
    return render(request, "forum_delete.html", {"post": post, "cancel": location(post)})


def reactions(request, posts):
    counts = (
        ForumReaction.objects.filter(post__in=posts)
        .values("post_id", "emoji")
        .annotate(total=Count("pk"), mine=Count("pk", filter=Q(user_id=request.user.pk)))
    )
    values = {(row["post_id"], row["emoji"]): row for row in counts}
    for post in posts:
        post.buttons = [
            (emoji, label[english(request)], values.get((post.pk, emoji))) for emoji, label in REACTIONS.items()
        ]


@never_cache
@require_POST
@transaction.atomic
def react(request, pk):
    member(request.user)
    project = selected_project(request)
    emoji = request.POST.get("emoji")
    if emoji not in REACTIONS:
        return HttpResponseBadRequest()
    _, post = load_post(request, project, pk)
    if not within_limit(request.user, "react", 90):
        return render(request, "error.html", {"status": 429}, status=429)
    reaction, created = ForumReaction.objects.get_or_create(post=post, user=request.user, emoji=emoji)
    if not created:
        reaction.delete()
    if request.headers.get("X-Requested-With") == "XMLHttpRequest":
        reactions(request, [post])
        return render(request, "forum_reactions.html", {"post": post})
    return redirect(location(post))


@never_cache
@require_http_methods(["GET", "POST"])
@transaction.atomic
def topic(request, pk):
    project = selected_project(request)
    threads = topics(project)
    if request.method == "POST":
        member(request.user)
        threads = threads.select_for_update()
    thread = get_object_or_404(threads, pk=pk)
    data = context(request, project)
    replies = thread.replies.select_related("author__github", "reply_to__author__github").order_by("pk")
    target = get_object_or_404(replies, pk=public_id(request, "reply")) if "reply" in request.GET else None
    status = 200
    if request.method == "POST":
        result, status = save_post(request, data, thread, None, target)
        if status == 200:
            return redirect(location(result))
        data["error"] = result
    pages = Paginator(replies, PAGE_SIZE).get_page(request.GET.get("page"))
    thread.label = data["categories"][thread.category]
    posts = [thread, *pages]
    reactions(request, posts)
    admin = is_administrator(request.user)
    for post in posts:
        post.can_edit = post.author_id == request.user.pk and (admin or not thread.locked)
        post.can_delete = (
            admin or post.can_edit and (post != thread or not (thread.pinned_at or pages.paginator.count))
        )
    data.update(thread=thread, pages=pages, target_post=target)
    return render(request, "forum_topic.html", data, status=status)
