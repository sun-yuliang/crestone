"""Submission policy shared by the author page, agent API and operator command."""

import gzip
import hashlib
import re
import shutil
import tarfile
import zlib
from datetime import timedelta
from math import ceil

from django.conf import settings
from django.contrib.auth.models import User
from django.core.exceptions import PermissionDenied
from django.db import IntegrityError, transaction
from django.http import Http404
from django.utils import timezone

from worker.fairness import content_digest
from worker.unpack import MAX_UPLOAD, entries

from .models import Engine, Job, SubmissionDevice, Version
from .projects import PROJECTS

HOURLY_LIMIT = 10
STATUS_MESSAGES = {
    "pending": ("等待验证", "Awaiting validation"),
    "duplicate": (
        "与已参赛版本内容相同，请提交有实际改动的新版本。",
        "Identical to an accepted version. Submit a materially updated build.",
    ),
    "revoked": ("已取消授权，未换版。", "Authorization revoked. No version change."),
    "passed": ("测试通过", "Passed"),
    "entry": ("缺少可执行的 pbrain", "Missing executable pbrain"),
    "archive": ("检查 tar.gz 格式、大小、路径及链接", "Check tar.gz format, limits, paths and links"),
    "timeout": ("运行超时，检查启动耗时、输出刷新和 time_left", "Timeout. Check startup, flushing and time_left"),
    "illegal": ("落子越界或重复", "Illegal move"),
    "protocol": (
        "START 须回复 OK，落子只回复 x,y 并换行刷新",
        "Reply OK to START, then x,y with a newline and flush",
    ),
    "crash": (
        "程序提前退出，请检查 Linux 架构、运行库和内存",
        "Process exited early. Check Linux architecture, libraries and memory.",
    ),
}


class SubmissionError(Exception):
    def __init__(self, zh, en, status=400, retry_after=None):
        super().__init__(zh)
        self.zh, self.en = zh, en
        self.status, self.retry_after = status, retry_after


def availability(engine):
    if not engine.pk:
        return False, None
    pending = engine.versions.filter(status="pending").exists()
    if engine.is_official:
        return pending, None
    # Each account has one engine per competition. Count queued attempts, including failures.
    window = timedelta(hours=1)
    recent = (
        engine.versions.filter(created__gt=timezone.now() - window)
        .order_by("-created")
        .values_list("created", flat=True)
    )
    oldest = recent[HOURLY_LIMIT - 1 : HOURLY_LIMIT].first()
    return pending, oldest + window if oldest else None


def check_name(name):
    if not re.fullmatch(r"[\w][\w .+-]{0,31}", name):
        raise SubmissionError(
            "请检查引擎名称，长度为 1 至 32 个字符。", "Use a valid engine name of 1–32 characters."
        )


def default_name(account):
    return account.github.login[:32]


def account_engine(account, project):
    # Display the default name without reserving it before the first submission.
    return Engine.objects.filter(project=project, owner_id=account.pk).first() or Engine(
        project=project, owner_id=account.pk, name=default_name(account)
    )


def locked_account(user):
    account = (
        User.objects.select_for_update()
        .select_related("github")
        .filter(pk=user.pk, is_active=True, github__isnull=False)
        .first()
    )
    if not account:
        raise PermissionDenied
    return account


def save_engine_name(user, project, name):
    check_name(name)
    try:
        with transaction.atomic():
            locked_account(user)
            Engine.objects.update_or_create(owner=user, project=project, defaults={"name": name})
    except IntegrityError as exc:
        raise SubmissionError("此项目中已有同名引擎。", "This name is taken in this competition.") from exc


def author_engine(account, project, engine_id):
    engines = Engine.objects.select_for_update().filter(project=project, owner_id=account.pk)
    if engine_id is not None:
        engine = engines.filter(pk=engine_id).first()
        if not engine:
            raise Http404
        return engine
    engine, _ = engines.get_or_create(
        project=project,
        owner_id=account.pk,
        defaults={"name": default_name(account)},
    )
    return engine


def upload_digest(upload):
    """Hash regular file contents in a bounded stream. Never extract or run them."""
    hashes = []
    try:
        for _, source in entries(upload):
            if source is not None:
                hashes.append(hashlib.file_digest(source, "sha256").digest())
    except (tarfile.TarError, gzip.BadGzipFile, EOFError, zlib.error, ValueError, OverflowError, RecursionError):
        # The isolated validator remains responsible for malformed archives.
        return None
    finally:
        upload.seek(0)
    return content_digest(hashes) if hashes else None


def reject_duplicate(engine, digest):
    if not digest:
        return
    history = engine.versions.filter(status="passed")
    duplicate = history.filter(fingerprint=digest).exists()
    if not duplicate:
        # Older installations may have accepted packages without a digest.
        for old in history.filter(fingerprint="").only("package"):
            if not old.package:
                continue
            try:
                with old.package.open("rb") as upload:
                    previous = upload_digest(upload)
            except OSError as exc:
                raise SubmissionError(
                    "暂时无法核对历史版本，请稍后重试。", "Cannot check earlier versions. Try again later.", 503
                ) from exc
            if previous == digest:
                duplicate = True
                break
            if previous:
                history.filter(pk=old.pk, fingerprint="").update(fingerprint=previous)
    if duplicate:
        raise SubmissionError(
            "与自己的已参赛版本内容完全相同，请修改后再提交。",
            "Identical to one of your accepted versions. Submit a changed build.",
            409,
        )


def check_availability(engine):
    pending, until = availability(engine)
    if pending:
        raise SubmissionError("正在进行验证，请等待结果。", "Validation is still in progress.", 409)
    if until:
        seconds = max(1, ceil((until - timezone.now()).total_seconds()))
        raise SubmissionError(
            f"本项目每小时最多提交 {HOURLY_LIMIT} 次，请稍后重试。",
            f"Limit of {HOURLY_LIMIT} submissions per hour for this competition.",
            429,
            seconds,
        )


def enqueue(upload, *, user, project, engine_id=None, official_name=None, device=None):
    if project not in PROJECTS:
        raise SubmissionError("请选择已开放的参赛项目。", "Select an available competition.")
    if not upload or not upload.name.endswith(".tar.gz") or not 0 < upload.size <= MAX_UPLOAD:
        raise SubmissionError("请选择不超过 256 MiB 的 .tar.gz 文件。", "Select a .tar.gz file up to 256 MiB.")
    if user is None:
        check_name(official_name or "")
    else:
        # Fast rejection avoids decompressing up to 1 GiB for a blocked upload.
        # The locked check below remains authoritative if another client wins the race.
        existing = Engine.objects.filter(owner=user, project=project).first()
        if engine_id is not None and (not existing or existing.pk != engine_id):
            raise Http404
        if existing:
            check_availability(existing)
    settings.MEDIA_ROOT.mkdir(parents=True, exist_ok=True)
    if shutil.disk_usage(settings.MEDIA_ROOT).free < (4 << 30) + upload.size:
        raise SubmissionError("存储空间不足，暂停提交。", "Submissions paused due to low disk space.")

    digest = upload_digest(upload)
    version = None
    try:
        with transaction.atomic():
            if user is None:
                # Only the management command can enter this branch.
                account = None
                engine, _ = Engine.objects.select_for_update().get_or_create(
                    project=project,
                    name__iexact=official_name,
                    owner=None,
                    defaults={"name": official_name},
                )
            else:
                # Serialize web and API submissions before checking the rolling limit.
                account = locked_account(user)
                if device is not None:
                    # Recheck after upload. Lock the account before the device, as in approval.
                    device = (
                        SubmissionDevice.objects.select_for_update()
                        .filter(
                            pk=device.pk,
                            digest=device.digest,
                            user=account,
                            project=project,
                            approved_at__isnull=False,
                            revoked=False,
                        )
                        .first()
                    )
                    if not device:
                        raise PermissionDenied
                engine = author_engine(account, project, engine_id)
            check_availability(engine)
            reject_duplicate(engine, digest)
            version = Version(
                engine=engine, submitted_by=account.github if account else None, package=upload, device=device
            )
            version.save()
            Job.objects.create(first=version)
            if device is not None:
                device.last_used_at = version.created
                device.save(update_fields=["last_used_at"])
            return version
    except Exception as exc:
        # File storage is outside the database transaction. Remove only our new file.
        if version and version.package.name and version.package._committed:
            version.package.delete(save=False)
        if not isinstance(exc, IntegrityError):
            raise
        if user is not None:
            raise SubmissionError(
                "名称已被使用，请在账号设置中修改引擎名称。", "Name already taken. Change it in Account settings."
            ) from exc
        raise SubmissionError("引擎名称已被使用。", "Engine name already taken.") from exc
