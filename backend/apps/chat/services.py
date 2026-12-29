"""Chat business logic.

Everything here is called from both the REST views and the WebSocket consumer.
That is deliberate: sending a message over the socket and sending it over HTTP
must produce the same rows, the same fan-out and the same errors, or the two
paths will quietly diverge and only one of them will be tested.
"""

import logging
from uuid import UUID

from django.db import IntegrityError, transaction
from django.db.models import (
    BigIntegerField,
    Count,
    DateTimeField,
    Exists,
    F,
    IntegerField,
    OuterRef,
    Prefetch,
    Q,
    QuerySet,
    Subquery,
    Value,
)
from django.db.models.functions import Coalesce
from django.utils import timezone

from apps.chat import broadcast
from apps.chat.models import (
    Conversation,
    ConversationStatus,
    ConversationType,
    Message,
    MessageType,
    Participant,
    Reaction,
)
from apps.chat.payloads import conversation_payload, message_payload
from apps.core.errors import DomainError
from apps.core.locking import lock_players
from apps.users.models import User

logger = logging.getLogger("ft.chat")

PREVIEW_LABELS = {
    MessageType.SYSTEM: "پیام سیستمی",
    MessageType.GAME_PROMPT: "سؤال بازی",
    MessageType.GAME_ANSWER: "پاسخ بازی",
}


# ---------------------------------------------------------------------------
# Queries
# ---------------------------------------------------------------------------


def conversations_for(
    user: User, *, with_participants: bool = False
) -> QuerySet[Conversation]:
    """The user's chat list, with unread counts, in a fixed number of queries.

    The nested subquery is the price of not doing a count per row; this list is
    fetched on nearly every app launch, so an N+1 here is felt immediately.

    `with_participants` prefetches the members as `active_members`. Callers that
    render names and avatars must use it — asking for them per row turned this
    into 41 queries for 20 conversations, and the cost grows with exactly the
    people who use the product most.
    """
    my_participation = Participant.objects.filter(
        conversation=OuterRef("pk"), user=user, left_at__isnull=True
    )

    # Two flat annotations rather than one nested subquery. Nesting the read
    # cursor inside the unread count makes its OuterRef resolve against the
    # message queryset instead of the conversation, which Postgres rejects as
    # `uuid = bigint` — correct, and easy to write by accident.
    conversations = (
        Conversation.objects.filter(
            participants__user=user, participants__left_at__isnull=True
        )
        .annotate(
            last_read=Coalesce(
                Subquery(
                    my_participation.values("last_read_message_id")[:1],
                    output_field=BigIntegerField(),
                ),
                Value(0),
                output_field=BigIntegerField(),
            ),
            my_hidden_at=Subquery(
                my_participation.values("hidden_at")[:1],
                output_field=DateTimeField(),
            ),
        )
        # Deleted by this user and nothing has happened since. A newer message
        # brings the row back, which is what people expect when someone writes
        # to them again after they cleared the chat. Compared against the
        # annotation with F(); OuterRef only resolves inside a subquery.
        .exclude(
            Q(my_hidden_at__isnull=False) & Q(last_message_at__lte=F("my_hidden_at"))
        )
    )

    unread = (
        Message.objects.filter(
            conversation=OuterRef("pk"),
            is_deleted=False,
            id__gt=OuterRef("last_read"),
        )
        .exclude(sender=user)
        .order_by()
        .values("conversation")
        .annotate(total=Count("id"))
        .values("total")
    )

    queryset = conversations.annotate(
        unread_count=Coalesce(Subquery(unread, output_field=IntegerField()), 0)
    ).distinct()

    if with_participants:
        queryset = queryset.prefetch_related(
            Prefetch(
                "participants",
                queryset=Participant.objects.filter(
                    left_at__isnull=True
                ).select_related("user"),
                to_attr="active_members",
            )
        )
    return queryset


def active_participant(user: User, conversation_id) -> Participant:
    participant = Participant.objects.select_related("conversation").filter(
        conversation_id=conversation_id, user=user, left_at__isnull=True
    ).first()
    if participant is None:
        raise DomainError("not_a_participant", "شما عضو این گفتگو نیستید.", 403)
    return participant


def participant_user_ids(conversation_id) -> list[int]:
    return list(
        Participant.objects.filter(
            conversation_id=conversation_id, left_at__isnull=True
        ).values_list("user_id", flat=True)
    )


def participants_of(conversation_id) -> list[User]:
    return [
        p.user
        for p in Participant.objects.filter(
            conversation_id=conversation_id, left_at__isnull=True
        ).select_related("user")
    ]


# ---------------------------------------------------------------------------
# Membership
# ---------------------------------------------------------------------------


@transaction.atomic
def create_room(owner: User, max_players: int = 8) -> Conversation:
    conversation = Conversation.objects.create(
        type=ConversationType.ROOM,
        status=ConversationStatus.WAITING,
        code=Conversation.generate_code(),
        max_players=max(2, min(8, max_players)),
        owner=owner,
    )
    Participant.objects.create(conversation=conversation, user=owner)
    logger.info(
        "chat.room_created",
        extra={"event": "chat.room_created", "conversation_id": str(conversation.id)},
    )
    return conversation


@transaction.atomic
def get_or_create_system_conversation(user: User) -> Conversation:
    """Return the user's single inbox for notices written by the service team."""
    lock_players([user.pk])
    conversation = (
        Conversation.objects.select_for_update()
        .filter(is_system=True, owner=user)
        .first()
    )
    if conversation is None:
        conversation = Conversation.objects.create(
            type=ConversationType.DIRECT,
            status=ConversationStatus.ACTIVE,
            max_players=2,
            owner=user,
            is_system=True,
        )
        Participant.objects.create(conversation=conversation, user=user)
    else:
        conversation.status = ConversationStatus.ACTIVE
        conversation.save(update_fields=["status"])
        Participant.objects.filter(conversation=conversation, user=user).update(
            left_at=None, hidden_at=None
        )
    return conversation


@transaction.atomic
def join_by_code(user: User, code: str) -> tuple[Conversation, bool]:
    conversation = (
        Conversation.objects.select_for_update()
        .filter(code=code.strip().upper(), type=ConversationType.ROOM)
        .first()
    )
    if conversation is None:
        raise DomainError("room_not_found", "روم با این کد پیدا نشد.", 404)
    if conversation.status == ConversationStatus.CLOSED:
        raise DomainError("room_closed", "این روم بسته شده است.", 410)

    existing = Participant.objects.filter(conversation=conversation, user=user).first()
    if conversation.is_daring and not existing:
        raise DomainError("private_room", "این روم فقط برای دو هم‌بازی اولیه است.", 403)
    if existing and existing.left_at is None:
        return conversation, False

    from apps.game.models import SessionStatus, Stage
    if conversation.game_sessions.filter(status=SessionStatus.ACTIVE, stage=Stage.XXX).exists():
        raise DomainError("private_stage", "ورود در این مرحله ممکن نیست.", 409)

    active_count = conversation.active_participants.count()
    if active_count >= conversation.max_players:
        raise DomainError("room_full", "ظرفیت روم تکمیل است.", 409)

    # Nobody should be matched into a room with someone they blocked.
    for other in participants_of(conversation.id):
        if user.blocks_or_blocked_by(other):
            raise DomainError(
                "blocked", "امکان ورود به این روم وجود ندارد.", 403
            )

    # A room code must not expose a past adult round to a late joiner.
    since = existing.left_at if existing else None
    sensitive = conversation.messages.filter(type=MessageType.GAME_PROMPT, meta__stage=Stage.XXX)
    if since:
        sensitive = sensitive.filter(created_at__gte=since)
    cutoff = 0
    if sensitive.exists():
        cutoff = conversation.messages.order_by("-id").values_list("id", flat=True).first() or 0
    if existing:
        existing.left_at = None
        existing.cleared_before_id = max(existing.cleared_before_id, cutoff)
        existing.save(update_fields=["left_at", "cleared_before_id"])
    else:
        Participant.objects.create(conversation=conversation, user=user, cleared_before_id=cutoff)

    transaction.on_commit(
        lambda: post_system_message(
            conversation, f"{user.display_name or user.username} وارد شد."
        )
    )
    return conversation, True


@transaction.atomic
def leave(user: User, conversation: Conversation) -> None:
    conversation = Conversation.objects.select_for_update().get(pk=conversation.pk)
    participant = active_participant(user, conversation.id)
    from apps.matchmaking.quota import close_pending
    close_pending(conversation.pk)
    participant.left_at = timezone.now()
    participant.save(update_fields=["left_at"])

    # A room outlives the people currently in it. Two players who got on well
    # but have not yet sent a friend request would otherwise lose each other
    # the moment they both closed the tab; the room stays until its owner ends
    # it deliberately.
    if conversation.owner_id == user.pk:
        successor = (
            conversation.active_participants.order_by("joined_at")
            .values_list("user_id", flat=True)
            .first()
        )
        conversation.owner_id = successor
        conversation.save(update_fields=["owner"])

    name = user.display_name or user.username
    transaction.on_commit(lambda: post_system_message(conversation, f"{name} خارج شد."))

    # Imported here rather than at module level: game imports chat, so a
    # top-level import in this direction would be a cycle. Leaving mid-game is
    # a defined transition — the engine drops the player from the turn order
    # and keeps going for everyone else.
    from apps.game import services as game_services

    game_services.on_participant_left(conversation.id, user.pk)


def pair_conversations(a: User, b: User):
    """Only genuine two-person histories; never reuse a former group."""
    # Restrict by both indexed memberships first. Counting participants in
    # every historic room for each pair scales with the entire installation.
    others = Participant.objects.filter(conversation_id=OuterRef("pk")).exclude(user__in=[a, b])
    return (
        Conversation.objects.filter(Q(type=ConversationType.DIRECT) | Q(max_players=2))
        .filter(participants__user=a)
        .filter(participants__user=b)
        .filter(~Exists(others))
        .order_by(F("last_message_at").desc(nulls_last=True), "-created_at")
    )


@transaction.atomic
def get_or_create_pair(a: User, b: User, *, room=False, preferred_id=None, is_daring=False) -> Conversation:
    # All entry points take the same ordered lock, including simultaneous
    # invitations, matchmaking and opening a friend's chat.
    lock_players([a.pk, b.pk])
    if a.pk == b.pk or a.blocks_or_blocked_by(b):
        raise DomainError("blocked", "امکان ارتباط با این کاربر وجود ندارد.", 403)
    candidates = pair_conversations(a, b)
    if preferred_id is not None:
        try:
            preferred_id = UUID(str(preferred_id))
        except (ValueError, TypeError):
            raise DomainError("invalid_conversation", "گفتگو نامعتبر است.", 400) from None
        candidates = candidates.filter(pk=preferred_id)
    conversation = candidates.select_for_update().first()
    if preferred_id is not None and conversation is None:
        raise DomainError("invalid_conversation", "این گفتگو متعلق به این دو بازیکن نیست.", 403)
    if conversation is None:
        conversation = Conversation.objects.create(
            type=ConversationType.ROOM if room else ConversationType.DIRECT,
            status=ConversationStatus.ACTIVE, max_players=2,
            owner=a if room else None,
            is_daring=is_daring,
            code=Conversation.generate_code() if room else None,
        )
        Participant.objects.bulk_create([
            Participant(conversation=conversation, user=a),
            Participant(conversation=conversation, user=b),
        ])
    else:
        conversation.status = ConversationStatus.ACTIVE
        if conversation.type == ConversationType.ROOM and conversation.owner_id not in [a.pk, b.pk]:
            conversation.owner = a
        if room:
            # Only a new match changes the mode of a reused two-person chat.
            conversation.is_daring = is_daring
        conversation.save(update_fields=["status", "owner", "is_daring"])
        # Keep read/clear cursors: reopening must not restore deleted messages.
        conversation.participants.update(left_at=None)
        conversation.participants.filter(user=a).update(hidden_at=None)
        payload = conversation_payload(conversation, participants=participants_of(conversation.pk))
        transaction.on_commit(lambda: broadcast.to_users([a.pk, b.pk], "conv.updated", payload))
    return conversation


@transaction.atomic
def get_or_create_direct(a: User, b: User) -> Conversation:
    """Open their existing two-person history, regardless of how it began."""
    return get_or_create_pair(a, b)


@transaction.atomic
def close_room(user: User, conversation: Conversation) -> Conversation:
    """End a room for everyone. Only its owner may do this.

    Closing is the one way a room ends, so it is a deliberate act by a named
    person rather than a side effect of everyone happening to leave. History
    stays readable afterwards; only new messages stop.
    """
    conversation = Conversation.objects.select_for_update().get(pk=conversation.pk)
    if conversation.type != ConversationType.ROOM:
        raise DomainError("not_a_room", "این گفتگو روم نیست.", 400)
    if conversation.status == ConversationStatus.CLOSED:
        return conversation
    if conversation.owner_id != user.pk:
        raise DomainError("not_room_owner", "فقط سازنده‌ی روم می‌تواند آن را ببندد.", 403)

    active_participant(user, conversation.id)

    from apps.matchmaking.quota import close_pending
    close_pending(conversation.pk)
    conversation.status = ConversationStatus.CLOSED
    conversation.save(update_fields=["status"])

    from apps.game import services as game_services

    session = game_services.active_session(conversation.id)
    if session is not None:
        game_services.end_game(session, "room_closed")

    logger.info(
        "chat.room_closed",
        extra={
            "event": "chat.room_closed",
            "conversation_id": str(conversation.id),
            "user_id": user.pk,
        },
    )

    post_system_message(conversation, "روم بسته شد.", meta={"room": "closed"})
    recipients = participant_user_ids(conversation.id)
    transaction.on_commit(
        lambda: broadcast.to_users(
            recipients, "conv.updated", conversation_payload(conversation)
        )
    )
    return conversation


@transaction.atomic
def delete_for_me(user: User, conversation: Conversation) -> None:
    """Remove a conversation from one person's list.

    Nothing is destroyed. The other side keeps the room and every message in
    it, because those messages are theirs too — a delete that reached into
    someone else's history would be a way to erase evidence, not a tidy-up.

    Leaving a room as well as hiding it is deliberate: a room you deleted
    should stop involving you, and you kept the code if you want back in. A
    private chat only hides, so the other person can still reach you.
    """
    conversation = Conversation.objects.select_for_update().get(pk=conversation.pk)
    participant = active_participant(user, conversation.id)
    from apps.matchmaking.quota import close_pending
    close_pending(conversation.pk)

    last_id = (
        Message.objects.filter(conversation=conversation)
        .order_by("-id")
        .values_list("id", flat=True)
        .first()
        or 0
    )
    participant.hidden_at = timezone.now()
    participant.cleared_before_id = last_id
    participant.save(update_fields=["hidden_at", "cleared_before_id"])

    logger.info(
        "chat.conversation_deleted",
        extra={
            "event": "chat.conversation_deleted",
            "conversation_id": str(conversation.id),
            "user_id": user.pk,
        },
    )

    if conversation.type == ConversationType.ROOM:
        leave(user, conversation)


# ---------------------------------------------------------------------------
# Messages
# ---------------------------------------------------------------------------


def _preview_for(message: Message) -> str:
    if message.type == MessageType.ATTACHMENT:
        return {"image": "📷 عکس", "video": "🎬 ویدئو", "voice": "🎤 پیام صوتی", "audio": "🎵 فایل صوتی"}.get(message.attachment_info.get("kind"), "📎 فایل")
    if message.type == MessageType.TEXT:
        return message.body[:120]
    if message.type == MessageType.SYSTEM and message.conversation.is_system:
        return message.body[:120]
    return PREVIEW_LABELS.get(message.type, "")[:120]


@transaction.atomic
def post_message(
    *,
    conversation: Conversation | UUID,
    sender: User | None,
    body: str,
    client_id: str = "",
    message_type: str = MessageType.TEXT,
    reply_to_id: int | None = None,
    meta: dict | None = None,
    attachment_name: str = "",
    attachment_info: dict | None = None,
) -> tuple[Message, bool]:
    """Append a message and fan it out. Returns (message, created).

    `created=False` means this exact client_id was already stored — a retry
    after a dropped connection, not a second message. Returning the original
    instead of raising lets the client reconcile its optimistic bubble either
    way.
    """
    answer_turn = None
    if sender is not None:
        room_id = conversation.pk if isinstance(conversation, Conversation) else conversation
        conversation = (
            Conversation.objects.select_for_update(of=("self",))
            .annotate(ai_deadline=F("aiconversation__expires_at"))
            .filter(pk=room_id).first()
        )
        # Membership can change between a preliminary read and the room lock.
        # This same list serves authorization and the eventual fan-out.
        recipients = participant_user_ids(room_id) if conversation else []
        if sender.pk not in recipients:
            raise DomainError("not_a_participant", "شما عضو این گفتگو نیستید.", 403)
        if conversation.is_system:
            raise DomainError(
                "system_conversation_read_only",
                "این گفتگو فقط برای دریافت پیام‌های سیستم است.",
                403,
            )
        # ``client_id`` is a caller supplied retry key.  It is scoped to the
        # conversation, but it must also be bound to the original sender.  The
        # attachment path performs this check before calling us; keeping it in
        # the shared service closes the race and protects any future message
        # transport that reuses ``post_message``.
        if client_id:
            existing = Message.objects.filter(conversation=conversation, client_id=client_id).first()
            if existing is not None:
                if existing.sender_id != sender.pk:
                    raise DomainError("invalid_client_id", "شناسهٔ پیام نامعتبر است.", 409)
                return existing, False
    elif not isinstance(conversation, Conversation):
        raise ValueError("Server-generated messages require a conversation")
    if sender is not None and message_type == MessageType.TEXT:
        # Game transitions lock this same row. Resolve the turn on the server,
        # so stale clients and simultaneous sends cannot answer twice.
        from apps.game.models import SessionStatus, Turn, TurnStatus
        candidate = Turn.objects.filter(
            session__conversation=conversation, session__status=SessionStatus.ACTIVE,
        ).select_related("session").order_by("-index").first()
        if candidate and candidate.player_id == sender.pk and candidate.status == TurnStatus.ANSWERING:
            answer_turn = candidate
    # A closed room keeps its history but takes no new lines. System messages
    # are exempt so the closing notice itself can be written.
    if message_type != MessageType.SYSTEM and (sender is None or conversation.ai_deadline is not None):
        from apps.ai_players.services import assert_session_open
        assert_session_open(conversation.pk)
    if (
        conversation.status == ConversationStatus.CLOSED
        and message_type != MessageType.SYSTEM
    ):
        raise DomainError("room_closed", "این روم بسته شده است.", 410)

    body = (body or "").strip()
    if message_type == MessageType.TEXT and not body:
        raise DomainError("empty_message", "پیام خالی است.")
    if len(body) > 2000:
        raise DomainError("message_too_long", "پیام خیلی طولانی است.")

    # Imported here rather than at module level: moderation imports chat.
    from apps.moderation import filters
    from apps.moderation import services as moderation

    if sender is not None:
        moderation.assert_not_blocked(sender, conversation)

        # Applied to what people write, not to what the game writes.
        result = filters.screen(body)
        if result.blocked:
            raise DomainError(
                "message_rejected",
                "این پیام قابل ارسال نیست.",
                422,
            )
        if result.masked:
            logger.info(
                "moderation.message_masked",
                extra={
                    "event": "moderation.message_masked",
                    "conversation_id": str(conversation.id),
                    "sender_id": sender.pk,
                },
            )
        body = result.text

    if reply_to_id is not None and not Message.objects.filter(
        pk=reply_to_id, conversation=conversation
    ).exists():
        raise DomainError("bad_reply", "پیام مرجع پیدا نشد.")

    if answer_turn is not None:
        message_type = MessageType.GAME_ANSWER
        meta = {**(meta or {}), "turn_id": answer_turn.pk, "choice": answer_turn.choice}

    try:
        with transaction.atomic():
            message = Message.objects.create(
                conversation=conversation,
                sender=sender,
                type=message_type,
                body=body,
                client_id=client_id or "",
                reply_to_id=reply_to_id,
                meta=meta or {},
                attachment=attachment_name,
                attachment_info=attachment_info or {},
            )
    except IntegrityError:
        existing = Message.objects.filter(
            conversation=conversation, client_id=client_id
        ).first()
        if existing is None:
            raise
        if sender is not None and existing.sender_id != sender.pk:
            raise DomainError("invalid_client_id", "شناسهٔ پیام نامعتبر است.", 409) from None
        return existing, False

    Conversation.objects.filter(pk=conversation.pk).update(
        last_message_at=message.created_at,
        last_message_preview=_preview_for(message),
    )
    conversation.last_message_at = message.created_at
    conversation.last_message_preview = _preview_for(message)

    from apps.matchmaking.quota import record_message
    record_message(message)

    # A message created a millisecond ago cannot have reactions yet. Saying so
    # here spares `message_payload` a SELECT on the busiest path in the app.
    message._prefetched_objects_cache = {"reactions": Reaction.objects.none()}

    if sender is None:
        recipients = participant_user_ids(conversation.id)
    payload = message_payload(message)
    # Deliver both frames in order using one Redis operation per recipient.
    conversation_data = conversation_payload(conversation)
    conversation_data["sender_id"] = message.sender_id
    transaction.on_commit(lambda: broadcast.to_users(
        recipients, "chat.message", payload,
        follow_up={"type": "conv.updated", "data": conversation_data},
    ))
    if answer_turn is not None:
        from apps.game.services import record_answer
        record_answer(answer_turn, message)

    logger.info(
        "chat.message_sent",
        extra={
            "event": "chat.message_sent",
            "conversation_id": str(conversation.id),
            "message_id": message.pk,
            "sender_id": sender.pk if sender else None,
        },
    )
    if sender is not None and not sender.is_ai and conversation.ai_deadline is not None:
        from apps.ai_players.services import notify
        transaction.on_commit(lambda: notify(conversation.pk))
    return message, True


def post_system_message(conversation: Conversation, body: str, meta: dict | None = None):
    return post_message(
        conversation=conversation,
        sender=None,
        body=body,
        message_type=MessageType.SYSTEM,
        meta=meta,
    )[0]


def history(
    conversation: Conversation,
    *,
    before: int | None = None,
    after: int | None = None,
    limit: int = 50,
    cleared_before_id: int = 0,
) -> list[Message]:
    """Cursor pagination in both directions.

    `after` is the reconnect path: a client that lost its socket asks for
    everything newer than the last id it holds, which is why message ids are
    monotonic integers rather than timestamps.
    """
    limit = max(1, min(100, limit))
    queryset = (
        Message.objects.filter(conversation=conversation, id__gt=cleared_before_id)
        .select_related("sender")
        .prefetch_related("reactions")
    )

    if after is not None:
        return list(queryset.filter(id__gt=after).order_by("id")[:limit])

    if before is not None:
        queryset = queryset.filter(id__lt=before)
    # Newest-first for the page query, then flipped so callers always receive
    # messages in reading order.
    return list(reversed(queryset.order_by("-id")[:limit]))


def mark_read(user: User, conversation_id, up_to_message_id: int) -> int:
    participant = active_participant(user, conversation_id)
    if up_to_message_id <= participant.last_read_message_id:
        return participant.last_read_message_id

    # Updates from multiple tabs may race. Never overwrite a newer cursor.
    changed = Participant.objects.filter(
        pk=participant.pk, last_read_message_id__lt=up_to_message_id
    ).update(last_read_message_id=up_to_message_id)
    if not changed:
        participant.refresh_from_db(fields=["last_read_message_id"])
        return participant.last_read_message_id

    broadcast.to_conversation(
        conversation_id,
        "chat.read",
        {
            "conversation_id": str(conversation_id),
            "user_id": user.pk,
            "up_to_message_id": up_to_message_id,
        },
    )
    return up_to_message_id


def set_reaction(user: User, message_id: int, emoji: str, op: str) -> dict:
    message = Message.objects.filter(pk=message_id).select_related("conversation").first()
    if message is None:
        raise DomainError("message_not_found", "پیام پیدا نشد.", 404)

    active_participant(user, message.conversation_id)

    if op != "remove":
        from apps.ai_players.services import assert_session_open
        from apps.moderation.services import assert_not_blocked
        assert_not_blocked(user, message.conversation)
        assert_session_open(message.conversation_id)
        if message.conversation.status == ConversationStatus.CLOSED:
            raise DomainError("room_closed", "این روم بسته شده است.", 410)
        if message.is_deleted:
            raise DomainError("message_deleted", "این پیام حذف شده است.", 409)

    emoji = (emoji or "").strip()
    if not emoji or len(emoji) > 8:
        raise DomainError("bad_emoji", "واکنش نامعتبر است.")
    from apps.billing.item_models import VISUALS
    from apps.billing.models import InventoryGrant
    if op != "remove" and emoji in VISUALS["REACTION"] and not InventoryGrant.objects.filter(user=user, snapshot__kind="REACTION", snapshot__visual=emoji).exists():
        raise DomainError("reaction_not_owned", "این واکنش ویژه در مجموعهٔ تو نیست.", 403)

    if op == "remove":
        Reaction.objects.filter(message=message, user=user, emoji=emoji).delete()
    else:
        op = "add"
        Reaction.objects.get_or_create(message=message, user=user, emoji=emoji)

    payload = {
        "conversation_id": str(message.conversation_id),
        "message_id": message.pk,
        "user_id": user.pk,
        "emoji": emoji,
        "op": op,
    }
    broadcast.to_users(participant_user_ids(message.conversation_id), "chat.reaction", payload)
    return payload
