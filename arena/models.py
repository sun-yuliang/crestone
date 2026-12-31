import uuid
from typing import ClassVar

from django.contrib.auth.models import User
from django.db import models
from django.db.models.functions import Lower
from django.utils import timezone

from .projects import GOMOKU


def package_path(_instance, _filename):
    return f"{uuid.uuid4().hex}.tar.gz"


class GitHubAccount(models.Model):
    github_id = models.PositiveBigIntegerField(primary_key=True)
    user = models.OneToOneField(User, related_name="github", on_delete=models.CASCADE)
    login = models.CharField(max_length=39)


class SiteBanner(models.Model):
    id = models.PositiveSmallIntegerField(primary_key=True, default=1, editable=False)
    MAX_NOTICES = 10
    NOTICE_LENGTH = 200

    # One line per notice. Publish and reorder the entire list under one revision.
    text = models.TextField(blank=True)
    published = models.BooleanField(default=False)
    revision = models.PositiveBigIntegerField(default=0)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints: ClassVar = [
            models.CheckConstraint(condition=models.Q(id=1), name="single_site_banner"),
            models.CheckConstraint(
                condition=models.Q(published=False) | ~models.Q(text=""), name="published_banner_has_text"
            ),
        ]

    @classmethod
    def visible_text(cls):
        return cls.objects.filter(pk=1, published=True).values_list("text", flat=True).first() or ""


class ForumPost(models.Model):
    # A topic has no thread. All replies belong directly to the topic, even
    # when they refer to another reply. Removing a quote never removes its children.
    project = models.SlugField(default=GOMOKU)
    author = models.ForeignKey(User, on_delete=models.PROTECT)
    thread = models.ForeignKey("self", null=True, related_name="replies", on_delete=models.CASCADE)
    reply_to = models.ForeignKey("self", null=True, related_name="+", on_delete=models.SET_NULL)
    title = models.CharField(max_length=120, blank=True)
    category = models.CharField(max_length=16, blank=True)
    body = models.TextField(max_length=10000)
    created = models.DateTimeField(default=timezone.now)
    edited = models.DateTimeField(null=True)
    revision = models.PositiveIntegerField(default=0)
    activity = models.DateTimeField(default=timezone.now)
    pinned_at = models.DateTimeField(null=True)
    locked = models.BooleanField(default=False)

    class Meta:
        indexes: ClassVar = [
            models.Index(
                fields=["project", "-pinned_at", "-activity", "-id"],
                condition=models.Q(thread=None),
                name="forum_topics",
            ),
            models.Index(fields=["thread", "id"], name="forum_replies"),
        ]
        constraints: ClassVar = [
            models.CheckConstraint(
                condition=(
                    models.Q(thread=None, reply_to=None) & ~models.Q(title="") & ~models.Q(category="")
                    | models.Q(thread__isnull=False, title="", category="", pinned_at=None, locked=False)
                ),
                name="forum_post_shape",
            )
        ]


class ForumReaction(models.Model):
    post = models.ForeignKey(ForumPost, related_name="reactions", on_delete=models.CASCADE)
    user = models.ForeignKey(User, on_delete=models.CASCADE)
    emoji = models.CharField(max_length=12)

    class Meta:
        constraints: ClassVar = [
            models.UniqueConstraint(fields=["post", "user", "emoji"], name="unique_forum_reaction")
        ]


class AccessWindow(models.Model):
    """Rate counters keyed without plaintext addresses."""

    key = models.CharField(primary_key=True, max_length=64)
    expires = models.DateTimeField(db_index=True)
    attempts = models.PositiveIntegerField(default=0)


def move_time(ms, moves):
    return round(ms / moves) if moves else None


class Results(models.Model):
    wins = models.PositiveIntegerField(default=0)
    draws = models.PositiveIntegerField(default=0)
    losses = models.PositiveIntegerField(default=0)
    clock_ms = models.PositiveBigIntegerField(default=0)
    move_count = models.PositiveBigIntegerField(default=0)

    class Meta:
        abstract = True

    @property
    def games(self):
        return self.wins + self.draws + self.losses

    @property
    def rate(self):
        return f"{100 * (self.wins + self.draws / 2) / self.games:.1f}%" if self.games else "—"

    @property
    def step_ms(self):
        return move_time(self.clock_ms, self.move_count)

    def add_result(self, color, result, ms, moves, n=1):
        if result == "draw":
            self.draws += n
        elif result == color:
            self.wins += n
        else:
            self.losses += n
        if moves is not None:
            self.clock_ms += ms
            self.move_count += moves


RESULT_FIELDS = ("wins", "draws", "losses", "clock_ms", "move_count")


class Engine(Results):
    # Standings are a snapshot of completed games between active versions only.
    project = models.SlugField(default=GOMOKU)
    name = models.CharField(max_length=32)
    owner = models.ForeignKey(User, null=True, on_delete=models.PROTECT)
    # Historical membership data never grants access to packages or submissions.
    members = models.ManyToManyField(User, related_name="teams", blank=True)
    rating = models.FloatField(default=1500)
    # Private prediction for the next match, initialized from the preceding release.
    match_prior = models.FloatField(null=True)
    # Fixed at publication, unlike the rolling prediction above.
    match_seed = models.FloatField(null=True)
    active = models.OneToOneField("Version", null=True, related_name="+", on_delete=models.PROTECT)

    class Meta:
        constraints: ClassVar = [
            models.UniqueConstraint("project", Lower("name"), name="unique_project_engine_name"),
            models.UniqueConstraint(fields=["project", "owner"], name="one_engine_per_project_owner"),
        ]

    @property
    def is_official(self):
        return self.owner_id is None


class SubmissionDevice(models.Model):
    """A single local client installation, limited to its owner's competition."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4)
    digest = models.CharField(max_length=64, unique=True, editable=False)
    project = models.SlugField()
    name = models.CharField(max_length=40)
    user = models.ForeignKey(User, null=True, on_delete=models.CASCADE)
    created = models.DateTimeField(auto_now_add=True, db_index=True)
    approved_at = models.DateTimeField(null=True)
    last_used_at = models.DateTimeField(null=True)
    revoked = models.BooleanField(default=False)


class Version(Results):
    # Historical totals survive changes to either participant's active version.
    engine = models.ForeignKey(Engine, related_name="versions", on_delete=models.PROTECT)
    submitted_by = models.ForeignKey(GitHubAccount, null=True, on_delete=models.PROTECT)
    device = models.ForeignKey(SubmissionDevice, null=True, on_delete=models.PROTECT, related_name="submissions")
    fingerprint = models.CharField(max_length=64, blank=True, db_index=True)
    # Retain historical samples without including them in current comparisons.
    sketch = models.JSONField(default=list)
    similar = models.BooleanField(default=False)
    # Keep inserts from older web processes valid during a rolling upgrade.
    similarity_ready = models.BooleanField(default=False, db_default=False)
    stage = models.CharField(max_length=16, blank=True)
    label = models.CharField(max_length=24, null=True, blank=True)
    package = models.FileField(upload_to=package_path)
    created = models.DateTimeField(auto_now_add=True)
    status = models.CharField(max_length=20, default="pending")
    play_check = models.JSONField(null=True)
    play_retry_after = models.DateTimeField(null=True)

    @property
    def playable(self):
        from worker.gomoku import PLAY_PASSED

        return self.status == "passed" and self.play_check == PLAY_PASSED

    @property
    def display_label(self):
        return "" if self.engine.is_official else self.label or f"#{self.pk}"

    class Meta:
        constraints: ClassVar = [
            models.UniqueConstraint("engine", Lower("label"), name="unique_version"),
            models.UniqueConstraint(
                fields=["engine"], condition=models.Q(status="pending"), name="one_pending_version_per_engine"
            ),
        ]
        ordering: ClassVar = ["-id"]


class AuditHour(models.Model):
    project = models.SlugField()
    hour = models.DateTimeField()
    first_seen = models.DateTimeField()
    peak = models.PositiveIntegerField(default=0)

    class Meta:
        constraints: ClassVar = [models.UniqueConstraint(fields=["project", "hour"], name="unique_audit_hour")]


class AuditMember(models.Model):
    # One record per signed-in account per active hour, independent of disposable games.
    slot = models.ForeignKey(AuditHour, related_name="members", on_delete=models.CASCADE)
    user = models.ForeignKey(User, on_delete=models.CASCADE)
    seen = models.DateTimeField(db_index=True)
    played = models.BooleanField(default=False)
    starts = models.PositiveIntegerField(default=0)
    moves = models.PositiveIntegerField(default=0)

    class Meta:
        constraints: ClassVar = [models.UniqueConstraint(fields=["slot", "user"], name="unique_audit_member")]


class PlayHost(models.Model):
    """Independent FIFO sequences for seats and individual CPU turns."""

    worker = models.UUIDField(null=True)
    heartbeat = models.DateTimeField(null=True)
    serial = models.PositiveBigIntegerField(default=0)
    seat_serial = models.PositiveBigIntegerField(default=0, db_default=0)
    checking = models.ForeignKey(Version, null=True, on_delete=models.SET_NULL)


class PlayGame(models.Model):
    """One account and a single controlling page, across devices and tabs."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4)
    owner = models.ForeignKey(User, on_delete=models.CASCADE)
    tab = models.UUIDField()
    hidden = models.BooleanField(default=False, db_default=False)
    version = models.ForeignKey(Version, on_delete=models.CASCADE)
    human = models.PositiveSmallIntegerField()
    state = models.CharField(max_length=12, default="human")
    wait_number = models.PositiveBigIntegerField(null=True, unique=True)
    last_play = models.DateTimeField(default=timezone.now)
    ticket = models.PositiveBigIntegerField(null=True, unique=True)
    revision = models.PositiveIntegerField(default=0, db_default=0)
    seen = models.DateTimeField()
    changed = models.DateTimeField()
    editing = models.BooleanField(default=False, db_default=False)
    setup_count = models.PositiveSmallIntegerField(default=0, db_default=0)
    moves = models.JSONField(default=list)
    reports = models.JSONField(default=dict)
    live = models.JSONField(default=dict)
    reason = models.CharField(max_length=16, blank=True)

    @property
    def sandbox_id(self):
        # The seat survives a rewind or restart, but the sandbox does not.
        return f"{self.pk}.{self.revision}" if self.revision else str(self.pk)

    class Meta:
        constraints: ClassVar = [
            models.UniqueConstraint(fields=["owner"], condition=~models.Q(state="done"), name="one_browser_game")
        ]


class RatingPoint(models.Model):
    """Ladder Elo at a settled game count, frozen when a release retires."""

    version = models.ForeignKey(Version, related_name="ratings", on_delete=models.CASCADE)
    games = models.PositiveIntegerField()
    rating = models.FloatField()
    reconstructed = models.BooleanField(default=False)

    class Meta:
        constraints: ClassVar = [
            models.UniqueConstraint(fields=["version", "games"], name="rating_by_game_count"),
        ]


class StaticProfile(models.Model):
    """One version or one named reference. Raw artifacts never enter the index."""

    project = models.SlugField()
    version = models.OneToOneField(Version, null=True, related_name="profile", on_delete=models.CASCADE)
    reference = models.CharField(max_length=48, blank=True)
    label = models.CharField(max_length=32, blank=True)
    author = models.CharField(max_length=64)
    revision = models.PositiveIntegerField()
    source = models.CharField(max_length=64)
    features = models.BinaryField()
    state = models.CharField(max_length=12)
    code_state = models.CharField(max_length=12, db_default="empty")
    weights_state = models.CharField(max_length=12, db_default="empty")
    complete = models.BooleanField(default=False)

    class Meta:
        constraints: ClassVar = [
            models.UniqueConstraint(
                fields=["project", "reference", "label"],
                condition=models.Q(version=None),
                name="one_reference_release",
            ),
        ]


class Posting(models.Model):
    """Inverted lookup of exact digests and typed approximate features."""

    profile = models.ForeignKey(StaticProfile, on_delete=models.CASCADE)
    kind = models.CharField(max_length=12)
    term = models.CharField(max_length=64)

    class Meta:
        indexes: ClassVar = [models.Index(fields=["kind", "term", "profile"], name="find_fingerprint")]


class Comparison(models.Model):
    """One cached result per unordered candidate pair."""

    first = models.ForeignKey(StaticProfile, related_name="+", on_delete=models.CASCADE)
    second = models.ForeignKey(StaticProfile, related_name="+", on_delete=models.CASCADE)
    score = models.FloatField(null=True)
    code = models.FloatField(null=True)
    weights = models.FloatField(null=True)
    evidence = models.JSONField(default=dict)

    class Meta:
        constraints: ClassVar = [
            models.CheckConstraint(condition=models.Q(first__lt=models.F("second")), name="ordered_comparison"),
            models.UniqueConstraint(fields=["first", "second"], name="one_version_comparison"),
            models.CheckConstraint(condition=models.Q(score__range=(0, 1)), name="valid_similarity"),
        ]


class Opening(models.Model):
    # Geometry, stone ownership and rule determine the permanent key.
    id = models.CharField(primary_key=True, max_length=64)
    project = models.SlugField()
    moves = models.JSONField()
    black_score = models.FloatField()
    active = models.BooleanField(default=True)

    class Meta:
        indexes: ClassVar = [models.Index(fields=["project", "active"], name="book_by_project")]
        constraints: ClassVar = [
            models.CheckConstraint(condition=models.Q(black_score__range=(0.45, 0.55)), name="balanced_opening"),
        ]


class Job(models.Model):
    # One version means validation. A retired pair may have only its verified first leg.
    first = models.ForeignKey(Version, related_name="+", on_delete=models.PROTECT)
    second = models.ForeignKey(Version, null=True, related_name="+", on_delete=models.PROTECT)
    # The deployed NOT NULL column retains positions from before the opening book.
    legacy_opening = models.JSONField(default=list)
    opening = models.ForeignKey(Opening, null=True, on_delete=models.PROTECT)
    # Zero identifies the validator, positive slots run paired games.
    slot = models.PositiveSmallIntegerField(null=True)
    lease = models.UUIDField(null=True)
    expires = models.DateTimeField(null=True)
    finished = models.DateTimeField(null=True, db_index=True)

    class Meta:
        constraints: ClassVar = [
            models.UniqueConstraint(
                fields=["slot"], condition=models.Q(finished=None), name="one_unfinished_job_per_slot"
            ),
            models.CheckConstraint(
                condition=models.Q(opening=None)
                | (models.Q(second__isnull=False) & models.Q(first__lt=models.F("second"))),
                name="ordered_opening_versions",
            ),
            models.UniqueConstraint(fields=["first", "second", "opening"], name="one_pair_per_opening"),
        ]


class Game(models.Model):
    job = models.ForeignKey(Job, on_delete=models.PROTECT)
    black = models.ForeignKey(Version, related_name="+", on_delete=models.PROTECT)
    white = models.ForeignKey(Version, related_name="+", on_delete=models.PROTECT)
    black_ms = models.PositiveIntegerField()
    white_ms = models.PositiveIntegerField()
    black_moves = models.PositiveSmallIntegerField(null=True)
    white_moves = models.PositiveSmallIntegerField(null=True)
    result = models.CharField(max_length=5)
    reason = models.CharField(max_length=12)
    # Only historical games from before queue protocol 3 lack a move record.
    record = models.JSONField(null=True)
    # A retried result can arrive long after the referee stopped both clocks.
    ended_at = models.DateTimeField(default=timezone.now)
    created = models.DateTimeField(auto_now_add=True)

    def save(self, *args, **kwargs):
        if self._state.adding and self.record is not None:
            moves = len(self.record["moves"])
            self.white_moves = (moves + len(self.record["opening"]) % 2) // 2
            self.black_moves = moves - self.white_moves
        super().save(*args, **kwargs)

    class Meta:
        indexes: ClassVar = [models.Index(fields=["-ended_at", "-id"], name="game_end_order")]
        constraints: ClassVar = [models.UniqueConstraint(fields=["job", "black"], name="one_game_per_color")]
        ordering: ClassVar = ["-id"]


class Runtime(models.Model):
    """The single match worker reports only public sandbox capabilities."""

    details = models.JSONField()
    updated = models.DateTimeField(auto_now=True)
