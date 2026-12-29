from django.conf import settings
from django.db import models


class PromptType(models.TextChoices):
    TRUTH = "TRUTH", "حقیقت"
    DARE = "DARE", "جرئت"


class Category(models.TextChoices):
    # Keep stored keys stable for existing prompts, sessions and clients.
    FRIENDLY = "FRIENDLY", "معمولی"
    FUNNY = "FUNNY", "خصوصی"
    DEEP = "DEEP", "عمیق"
    BOLD = "BOLD", "جسورانه"


class Stage(models.IntegerChoices):
    ICE = 1, "یخ‌شکنی"
    CLOSE = 2, "صمیمی"
    PRIVATE = 3, "خصوصی"
    BOLD = 4, "جسورانه"
    UNCENSORED = 5, "بی‌سانسور"
    DEBATE = 6, "جنجالی"
    XXX = 7, "XXX"


class PromptSource(models.TextChoices):
    SEED = "SEED", "پیش‌فرض"
    USER = "USER", "پیشنهاد کاربر"


class PromptReviewStatus(models.TextChoices):
    PENDING = "PENDING", "در انتظار بررسی"
    APPROVED = "APPROVED", "تأییدشده"
    REJECTED = "REJECTED", "ردشده"


class Prompt(models.Model):
    """A question or challenge.

    This table is the product. The engine around it is a few hundred lines;
    whether people keep playing depends on whether these are worth answering.

    Dares are written to be performable *in a text room* — "describe", "tell
    someone", "write it in a strange way". A dare that requires standing up and
    doing something physical cannot be witnessed by strangers in a chat, so it
    silently becomes a skip.
    """

    type = models.CharField(max_length=5, choices=PromptType.choices)
    pack = models.ForeignKey("billing.DigitalItem", on_delete=models.PROTECT, null=True, blank=True,
                             limit_choices_to={"kind": "PACK"}, related_name="prompts")
    text = models.TextField(unique=True)
    stage = models.PositiveSmallIntegerField("مرحله", choices=Stage.choices, null=True, blank=True, db_index=True)
    category = models.CharField(
        max_length=10, choices=Category.choices, default=Category.FRIENDLY
    )
    # 1 safe with strangers · 2 personal · 3 bold. The room picks a ceiling;
    # the engine never serves above it.
    intensity = models.PositiveSmallIntegerField(default=1)
    min_players = models.PositiveSmallIntegerField(default=2)
    is_active = models.BooleanField(default=True)
    source = models.CharField(
        max_length=4, choices=PromptSource.choices, default=PromptSource.SEED, db_index=True
    )
    submitted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="prompt_suggestions",
    )
    review_status = models.CharField(
        max_length=8,
        choices=PromptReviewStatus.choices,
        default=PromptReviewStatus.PENDING,
        db_index=True,
    )
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="reviewed_prompts",
    )
    reviewed_at = models.DateTimeField(null=True, blank=True)
    review_note = models.CharField(max_length=300, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [
            models.Index(fields=["type", "category", "intensity", "is_active"]),
            models.Index(fields=["review_status", "source", "created_at"]),
        ]

    def __str__(self) -> str:
        return f"[{self.type}/{self.intensity}] {self.text[:50]}"

    def clean(self):
        from django.core.exceptions import ValidationError
        if self.pack_id and self.pack.kind != "PACK":
            raise ValidationError({"pack": "فقط بستهٔ سؤال مجاز است."})
        if self.pk and self.pack_id and Prompt.objects.filter(pk=self.pk, pack__isnull=True).exists():
            raise ValidationError({"pack": "سؤال رایگان موجود را نمی‌توان پشت خرید قرار داد؛ سؤال تازه بسازید."})


class PromptFeedbackValue(models.TextChoices):
    POSITIVE = "POSITIVE", "مناسب بود"
    NEGATIVE = "NEGATIVE", "مناسب نبود"


class PromptFeedback(models.Model):
    """A user's quality vote for a game question.

    The vote belongs to the prompt rather than a particular game session, so
    moderators get a useful signal over time.  The unique constraint makes a
    repeated tap an update instead of inflating the totals.
    """

    prompt = models.ForeignKey(Prompt, on_delete=models.CASCADE, related_name="feedbacks")
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="prompt_feedbacks")
    value = models.CharField(max_length=8, choices=PromptFeedbackValue.choices)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["prompt", "user"], name="unique_prompt_feedback_user"
            )
        ]
        indexes = [models.Index(fields=["prompt", "value"])]

    def __str__(self) -> str:
        return f"{self.user_id} → {self.prompt_id}: {self.value}"


class SessionStatus(models.TextChoices):
    ACTIVE = "ACTIVE", "در جریان"
    ENDED = "ENDED", "تمام‌شده"


class TurnStatus(models.TextChoices):
    CHOOSING = "CHOOSING", "در حال انتخاب"
    ANSWERING = "ANSWERING", "در حال پاسخ"
    CONFIRMING = "CONFIRMING", "در انتظار تأیید"
    DONE = "DONE", "انجام شد"
    SKIPPED = "SKIPPED", "رد شد"


class GameSession(models.Model):
    """A game running inside a conversation.

    The foreign key points this way round on purpose: a session belongs to a
    conversation, never the reverse. That is what lets the same engine run for
    strangers matched into a room and for two friends who started a game in the
    middle of their private chat.
    """

    conversation = models.ForeignKey(
        "chat.Conversation", on_delete=models.CASCADE, related_name="game_sessions"
    )
    prompt_pack = models.ForeignKey("billing.DigitalItem", on_delete=models.PROTECT, null=True, blank=True)
    status = models.CharField(
        max_length=8, choices=SessionStatus.choices, default=SessionStatus.ACTIVE
    )

    # Fixed at start so the order is stable and visible; players who leave are
    # removed from it rather than the order being recomputed each turn.
    turn_order = models.JSONField(default=list)
    turn_index = models.PositiveIntegerField(default=0)

    category = models.CharField(
        max_length=10, choices=Category.choices, blank=True
    )
    play_mode = models.CharField(max_length=12, default="CLASSIC", choices=[("CLASSIC", "جرئت یا حقیقت"), ("DEEP_TALK", "گفت‌وگوی عمیق")])
    max_intensity = models.PositiveSmallIntegerField(default=2)

    # A null stage denotes legacy games and independent prompt packs.
    stage = models.PositiveSmallIntegerField(choices=Stage.choices, null=True, blank=True)
    unlocked_stage = models.PositiveSmallIntegerField(default=Stage.ICE)
    stage_score = models.PositiveSmallIntegerField(default=0)
    queued_stage = models.PositiveSmallIntegerField(choices=Stage.choices, null=True, blank=True)
    stage_consents = models.JSONField(default=list, blank=True)

    # Avoids repeating a prompt inside one session; across sessions repetition
    # is fine and even welcome.
    used_prompt_ids = models.JSONField(default=list)

    started_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True
    )
    started_at = models.DateTimeField(auto_now_add=True)
    ended_at = models.DateTimeField(null=True, blank=True)
    ended_reason = models.CharField(max_length=32, blank=True)

    class Meta:
        indexes = [models.Index(fields=["conversation", "status"])]

    def __str__(self) -> str:
        return f"session {self.pk} in {self.conversation_id} ({self.status})"

    @property
    def round_number(self) -> int:
        """Which time around the table this is — a display figure only.

        A game has no planned length: it runs until somebody ends it, exactly
        like the room it lives in. Nothing here decides when the game is over,
        and there is deliberately no total to count towards.
        """
        if not self.turn_order:
            return 1
        return self.turn_index // len(self.turn_order) + 1


class Turn(models.Model):
    session = models.ForeignKey(
        GameSession, on_delete=models.CASCADE, related_name="turns"
    )
    player = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    index = models.PositiveIntegerField()

    status = models.CharField(
        max_length=10, choices=TurnStatus.choices, default=TurnStatus.CHOOSING
    )
    choice = models.CharField(max_length=5, choices=PromptType.choices, blank=True)
    prompt = models.ForeignKey(Prompt, on_delete=models.SET_NULL, null=True, blank=True)
    answer_message = models.ForeignKey(
        "chat.Message", on_delete=models.SET_NULL, null=True, blank=True
    )

    # Bumped on every transition. Nothing schedules against it any more —
    # turns have no deadlines — but it still makes a repeated confirmation or a
    # double-tapped button identifiable as acting on a turn that already moved.
    version = models.PositiveIntegerField(default=0)

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("index",)
        constraints = [
            models.UniqueConstraint(
                fields=["session", "index"], name="unique_turn_index"
            )
        ]

    def __str__(self) -> str:
        return f"turn {self.index} of session {self.session_id} ({self.status})"

    @property
    def is_open(self) -> bool:
        return self.status in (
            TurnStatus.CHOOSING,
            TurnStatus.ANSWERING,
            TurnStatus.CONFIRMING,
        )


class TurnConfirmation(models.Model):
    """One player vouching that the turn's player did what was asked.

    A turn moves on because people say it should, never because time passed.
    That is the whole point of the change: a room may sit on one turn for an
    hour while they talk about something else, and nothing should tidy it away
    underneath them.
    """

    turn = models.ForeignKey(
        Turn, on_delete=models.CASCADE, related_name="confirmations"
    )
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["turn", "user"], name="unique_turn_confirmation"
            )
        ]

    def __str__(self) -> str:
        return f"{self.user_id} confirmed turn {self.turn_id}"
