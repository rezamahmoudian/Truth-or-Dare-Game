from django.conf import settings
from django.db import models
from django.db.models import Q

from apps.game.models import Category
from apps.users.models import Gender

OPPOSITE_GENDER = {Gender.MALE: Gender.FEMALE, Gender.FEMALE: Gender.MALE}


class MatchMode(models.Model):
    """A row per way to start a game.

    Modes are data, not code. The owner intends to keep adding them, and this
    app ships as an installed APK — a hardcoded list would mean a store release
    for every new mode. The frontend renders whatever this table returns.
    """

    key = models.SlugField(max_length=32, unique=True)
    title = models.CharField(max_length=40)
    subtitle = models.CharField(max_length=80, blank=True)
    emoji = models.CharField(max_length=8, blank=True)
    accent = models.CharField(max_length=16, default="brand")

    size_min = models.PositiveSmallIntegerField(default=2)
    size_max = models.PositiveSmallIntegerField(default=2)

    # Blank means "anyone". Set to F or M for the gender-filtered modes.
    target_gender = models.CharField(max_length=1, choices=Gender.choices, blank=True)

    category = models.CharField(max_length=10, choices=Category.choices, blank=True)
    max_intensity = models.PositiveSmallIntegerField(default=2)

    min_age = models.PositiveSmallIntegerField(default=18)
    requires_premium = models.BooleanField(default=False)
    # Rolling 24-hour cap on engaged matches, never queue entries. The scarce-direction gender queue is the one that starves, and
    # an uncapped free filter is what starves it — see the notes in seed.
    daily_limit = models.PositiveSmallIntegerField(default=0)

    # After this long in the queue the constraints are relaxed and the user is
    # told. An unbounded wait in a filtered queue is the most common way these
    # products lose a first-time user.
    widen_after_seconds = models.PositiveSmallIntegerField(default=20)

    # Drives layout: featured modes are rendered large. Traffic should flow to
    # the queues that actually fill.
    is_featured = models.BooleanField(default=False)
    is_active = models.BooleanField(default=True)
    is_ai = models.BooleanField("بازی با هوش مصنوعی", default=False)
    is_daring = models.BooleanField("بازی جسورانه", default=False, editable=False)
    allow_ai_fallback = models.BooleanField(
        "اتصال خودکار به هوش مصنوعی", default=True,
        help_text="فقط برای صف دونفرهٔ رایگان و در صورت فعال بودن تنظیمات سراسری.",
    )
    sort_order = models.PositiveSmallIntegerField(default=100)

    class Meta:
        ordering = ("sort_order", "key")

    def __str__(self) -> str:
        return f"{self.key} ({self.title})"


class TicketState(models.TextChoices):
    QUEUED = "QUEUED", "در صف"
    MATCHED = "MATCHED", "جور شد"
    CANCELLED = "CANCELLED", "لغو شد"
    EXPIRED = "EXPIRED", "منقضی شد"


class MatchTicket(models.Model):
    """One person's request to be matched.

    Tickets live in Postgres rather than only in Redis: a Redis flush while
    people are queued would leave the database believing they are still
    waiting, and reconciling two sources of truth about who is in a queue is
    worse than the read cost of querying one. Redis still holds the matcher
    lock, which is the part that actually prevents split rooms.
    """

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="match_tickets"
    )
    mode = models.ForeignKey(MatchMode, on_delete=models.CASCADE)

    # Snapshotted at enqueue so a profile edit mid-queue cannot change what the
    # matcher already promised other people.
    my_gender = models.CharField(max_length=1, blank=True)
    want_gender = models.CharField(max_length=1, blank=True)
    size_min = models.PositiveSmallIntegerField(default=2)
    size_max = models.PositiveSmallIntegerField(default=2)
    category = models.CharField(max_length=10, blank=True)

    state = models.CharField(
        max_length=10, choices=TicketState.choices, default=TicketState.QUEUED
    )
    widened = models.BooleanField(default=False)
    # Immutable admission decision: free quota and wallet credits are separate.
    uses_credit = models.BooleanField(default=False)
    funding_expires_at = models.DateTimeField(null=True, blank=True, db_index=True)
    ai_consent = models.BooleanField(default=False)
    ai_fallback_at = models.DateTimeField(null=True, blank=True)
    conversation = models.ForeignKey(
        "chat.Conversation", on_delete=models.SET_NULL, null=True, blank=True
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    # Separate the search, connection, and actual usage. Closed pending tickets
    # stay free even when the same conversation is reopened for a friend chat.
    matched_at = models.DateTimeField(null=True, blank=True)
    quota_consumed_at = models.DateTimeField(null=True, blank=True, db_index=True)
    quota_closed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        indexes = [
            models.Index(fields=["state", "created_at"]),
            models.Index(
                fields=["user", "mode", "quota_consumed_at"],
                condition=Q(uses_credit=False, quota_consumed_at__isnull=False),
                name="match_free_usage",
            ),
            models.Index(
                fields=["conversation"],
                condition=Q(state="MATCHED", quota_consumed_at__isnull=True, quota_closed_at__isnull=True),
                name="match_pending_room",
            ),
        ]
        constraints = [
            # One live request per person. Without this, a client that
            # reconnects and re-enqueues would sit in the queue twice and could
            # be matched into two rooms at once.
            models.UniqueConstraint(
                fields=["user"],
                condition=Q(state="QUEUED"),
                name="one_active_ticket_per_user",
            )
        ]

    def __str__(self) -> str:
        return f"ticket {self.pk} {self.user_id} → {self.mode_id} ({self.state})"

    def valid_daring_player(self) -> bool:
        # Recheck the profile before a human or automatic match is committed.
        return (
            self.mode.is_active and self.user.is_active and not self.user.is_ai
            and self.user.gender == self.my_gender and self.want_gender == OPPOSITE_GENDER.get(self.my_gender)
            and (self.user.age or 0) >= max(18, self.mode.min_age)
            and self.mode.size_min == self.mode.size_max == self.size_min == self.size_max == 2
        )
