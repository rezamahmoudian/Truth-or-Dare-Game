"""The turn engine.

The server is the only authority on turn state. Clients never advance a turn
and never pick the next player — they render whatever snapshot they were last
handed.

**Nothing here runs on a clock.** A turn has no deadline. A room can sit on one
turn for an hour while the players talk about something else and then pick it
up again, which is how people actually use a chat. Advancement happens because
somebody says so:

    CHOOSING ──choose──▶ ANSWERING ──answer──▶ CONFIRMING ──confirm──▶ next
        │                     │                     │
        └──skip (own turn)────┴─────────────────────┴──▶ next
                              │
                     owner can force-advance from any of these

Who may confirm:

  * two players — the other one, and confirming makes it their turn
  * more players — more than half of everyone except the answerer
  * the room owner alone, at any point, answer or no answer

There is therefore always someone who can unstick a game: the owner. If they
leave, ownership passes to the longest-present player, so the button never
belongs to nobody.
"""

import logging
import random

from django.db import transaction
from django.db.models import Count, Q
from django.utils import timezone

from apps.chat import broadcast
from apps.chat import services as chat_services
from apps.chat.models import Conversation, ConversationType, MessageType
from apps.core.errors import DomainError
from apps.game import stages
from apps.game.models import (
    Category,
    GameSession,
    Prompt,
    PromptFeedback,
    PromptFeedbackValue,
    PromptReviewStatus,
    PromptType,
    SessionStatus,
    Stage,
    Turn,
    TurnConfirmation,
    TurnStatus,
)
from apps.game.payloads import session_payload
from apps.users.models import Gender, User

logger = logging.getLogger("ft.game")

MIN_PLAYERS = 2


@transaction.atomic
def set_prompt_feedback(user: User, conversation_id, message_id: int, value: str) -> dict:
    """Record one participant's vote for a question and fan it out live.

    A message id is required in addition to the prompt id.  That prevents a
    client from voting on an arbitrary question it has not actually seen in
    this conversation, while still aggregating votes across all games.
    """

    if value not in PromptFeedbackValue.values:
        raise DomainError("bad_prompt_feedback", "بازخورد نامعتبر است.")

    participant = chat_services.active_participant(user, conversation_id)
    message = (
        participant.conversation.messages
        .filter(pk=message_id, type=MessageType.GAME_PROMPT)
        .first()
    )
    if message is None:
        raise DomainError("prompt_message_not_found", "سؤال پیدا نشد.", 404)

    try:
        prompt_id = int((message.meta or {}).get("prompt_id"))
    except (TypeError, ValueError):
        prompt_id = 0
    if not prompt_id:
        try:
            turn_id = int((message.meta or {}).get("turn_id"))
        except (TypeError, ValueError):
            turn_id = 0
        prompt_id = Turn.objects.filter(pk=turn_id).values_list("prompt_id", flat=True).first() if turn_id else 0
    if not prompt_id:
        raise DomainError("prompt_message_invalid", "این پیام سؤال معتبر نیست.", 409)

    # Serialising on the prompt keeps the aggregate and the upsert consistent
    # when two players tap at the same time.
    prompt = Prompt.objects.select_for_update().filter(pk=prompt_id).first()
    if prompt is None:
        raise DomainError("prompt_not_found", "سؤال پیدا نشد.", 404)

    PromptFeedback.objects.update_or_create(
        prompt=prompt,
        user=user,
        defaults={"value": value},
    )
    totals = PromptFeedback.objects.filter(prompt=prompt).aggregate(
        positive=Count("id", filter=Q(value=PromptFeedbackValue.POSITIVE)),
        negative=Count("id", filter=Q(value=PromptFeedbackValue.NEGATIVE)),
    )
    payload = {
        "conversation_id": str(participant.conversation_id),
        "message_id": message.pk,
        "prompt_id": prompt.pk,
        "positive_count": totals["positive"] or 0,
        "negative_count": totals["negative"] or 0,
        "user_value": value,
    }
    broadcast_payload = {key: item for key, item in payload.items() if key != "user_value"}
    transaction.on_commit(lambda: broadcast.to_conversation(
        participant.conversation_id, "game.prompt_feedback", broadcast_payload
    ))
    return payload


# ---------------------------------------------------------------------------
# Queries
# ---------------------------------------------------------------------------


def active_session(conversation_id) -> GameSession | None:
    return GameSession.objects.filter(
        conversation_id=conversation_id, status=SessionStatus.ACTIVE
    ).first()


def current_turn(session: GameSession) -> Turn | None:
    return (
        session.turns.select_related("prompt")
        .annotate(confirm_count=Count("confirmations"))
        .order_by("-index")
        .first()
    )


def confirmed_by(turn: Turn) -> list[int]:
    return list(turn.confirmations.values_list("user_id", flat=True))


def latest_session(conversation_id) -> GameSession | None:
    """The newest game in this conversation, running or finished.

    Distinct from `active_session`, which means "a game is in progress" and is
    what the rules check. This one is for display: a screen opened after a game
    ended still has to know that one ended, otherwise the app offers "start a
    game" to people who just finished one and the fact that they played at all
    disappears on the next reload.
    """
    return (
        GameSession.objects.filter(conversation_id=conversation_id)
        .order_by("-id")
        .first()
    )


def state_of(conversation_id) -> dict:
    session = latest_session(conversation_id)
    if session is None:
        return session_payload(None)

    # A finished game has no turn to act on; every open turn was closed when it
    # ended. Sending the last one would invite the UI to render a dead turn.
    if session.status != SessionStatus.ACTIVE:
        return session_payload(session, None)

    turn = current_turn(session)
    return session_payload(
        session,
        turn,
        confirmations=confirmed_by(turn) if turn else [],
        required=required_confirmations(session, turn) if turn else 0,
    )


def _require_turn(turn_id: int) -> Turn:
    turn = (
        Turn.objects.select_related("session", "session__conversation", "prompt")
        .filter(pk=turn_id)
        .first()
    )
    if turn is None:
        raise DomainError("turn_not_found", "نوبت پیدا نشد.", 404)
    Conversation.objects.select_for_update().get(pk=turn.session.conversation_id)
    from apps.ai_players.services import assert_session_open
    assert_session_open(turn.session.conversation_id)
    turn.refresh_from_db()
    if not GameSession.objects.filter(pk=turn.session_id, status=SessionStatus.ACTIVE).exists():
        raise DomainError("game_ended", "این بازی تمام شده است.", 409)
    return turn


def _require_own_turn(user: User, turn_id: int, expected: str) -> Turn:
    turn = _require_turn(turn_id)
    if turn.player_id != user.pk:
        raise DomainError("not_your_turn", "نوبت شما نیست.", 403)
    if turn.status != expected:
        raise DomainError("wrong_turn_state", "این کار در این مرحله ممکن نیست.", 409)
    return turn


def friend_pair(conversation: Conversation) -> bool:
    from apps.users.models import Friendship, FriendshipStatus
    ids = chat_services.participant_user_ids(conversation.pk)
    if len(ids) != 2 or conversation.max_players != 2 or conversation.participants.count() != 2:
        return False
    a, b = ids
    return Friendship.objects.filter(
        Q(from_user_id=a, to_user_id=b) | Q(from_user_id=b, to_user_id=a),
        status=FriendshipStatus.ACCEPTED,
    ).exists()


def _can_play_deep(conversation: Conversation, players: list[User]) -> bool:
    if len(players) != 2 or conversation.max_players != 2 or players[0].blocks_or_blocked_by(players[1]):
        return False
    if conversation.is_daring and {p.gender for p in players} != {Gender.MALE, Gender.FEMALE}:
        return False
    for player in players:
        if not player.is_active:
            return False
        if player.is_ai and conversation.is_daring:
            # AI profiles store age on Persona, not on the linked user.
            from apps.ai_players.models import AIConversation
            if not AIConversation.objects.filter(
                conversation=conversation, persona__user=player, persona__age__gte=18,
                persona__gender=player.gender, persona__is_active=True,
            ).exists():
                return False
        elif (player.age or 0) < 18:
            return False
    return True


def is_owner(user: User, conversation: Conversation) -> bool:
    """A DIRECT chat has two equals, so either of them counts as the owner."""
    if conversation.type == ConversationType.DIRECT:
        return True
    return conversation.owner_id == user.pk


def required_confirmations(session: GameSession, turn: Turn | None) -> int:
    """How many other players have to vouch before the turn moves on.

    Strictly more than half of everyone except the person whose turn it is —
    so with two players the other one decides alone, and with five the answerer
    needs three of the remaining four.
    """
    if turn is None:
        return 0
    others = [pid for pid in session.turn_order if pid != turn.player_id]
    if not others:
        return 0
    return len(others) // 2 + 1


# ---------------------------------------------------------------------------
# Broadcasting
# ---------------------------------------------------------------------------


def _publish(session: GameSession, turn: Turn | None) -> None:
    payload = session_payload(
        session,
        turn,
        confirmations=confirmed_by(turn) if turn else [],
        required=required_confirmations(session, turn) if turn else 0,
    )
    broadcast.to_users(
        chat_services.participant_user_ids(session.conversation_id),
        "game.state",
        payload,
    )
    from apps.ai_players.services import notify
    notify(session.conversation_id)


def _publish_later(session: GameSession) -> None:
    transaction.on_commit(lambda: _publish(session, current_turn(session)))


# ---------------------------------------------------------------------------
# Prompt selection
# ---------------------------------------------------------------------------


def _pick_prompt(session: GameSession, prompt_type: str) -> Prompt:
    stages.ensure_permission(session)
    queryset = Prompt.objects.filter(
        pack_id=session.prompt_pack_id,
        type=prompt_type,
        is_active=True,
        review_status=PromptReviewStatus.APPROVED,
        intensity__lte=3 if session.stage and session.stage >= Stage.PRIVATE else session.max_intensity,
        min_players__lte=len(session.turn_order),
    )
    if session.stage:
        queryset = queryset.filter(stage=session.stage)
    else:
        # Category filters and legacy sessions may never bypass the stage locks.
        queryset = queryset.filter(stage__isnull=True)
    if session.category and not session.stage:
        queryset = queryset.filter(category=session.category)
    elif session.play_mode == "DEEP_TALK" and not session.stage:
        queryset = queryset.filter(category__in=[Category.FUNNY, Category.BOLD], type=PromptType.TRUTH)

    unused = queryset.exclude(pk__in=session.used_prompt_ids)
    # A replay exhausts only this stage and choice. Legacy games never recycle.
    if session.play_mode == "DEEP_TALK" and not session.category and not session.stage:
        preferred = Category.BOLD if random.random() < 0.7 else Category.FUNNY
        prompt = unused.filter(category=preferred).order_by("?").first()
        if prompt is None:
            prompt = unused.order_by("?").first()
    else:
        prompt = unused.order_by("?").first()

    if prompt is None and session.stage:
        pool = set(queryset.values_list("pk", flat=True))
        if pool:
            last = next((pk for pk in reversed(session.used_prompt_ids) if pk in pool), None)
            session.used_prompt_ids = [pk for pk in session.used_prompt_ids if pk not in pool]
            prompt = queryset.exclude(pk=last if len(pool) > 1 else None).order_by("?").first()

    if prompt is None:
        if queryset.exists():
            label = "حقیقت" if prompt_type == PromptType.TRUTH else "جرئت"
            raise DomainError(
                "prompts_exhausted",
                f"همهٔ سؤال‌های {label} با تنظیمات این بازی پرسیده شده‌اند. نوع دیگر را انتخاب کن یا بازی را پایان بده.",
                409,
            )
        raise DomainError("no_prompts", "سؤالی برای این تنظیمات پیدا نشد.", 503)

    if prompt.pk not in session.used_prompt_ids:
        session.used_prompt_ids = [*session.used_prompt_ids, prompt.pk]
        session.save(update_fields=["used_prompt_ids"])
    return prompt


# ---------------------------------------------------------------------------
# Lifecycle
# ---------------------------------------------------------------------------


@transaction.atomic
def start_game(
    user: User,
    conversation: Conversation,
    *,
    category: str = "",
    max_intensity: int = 2,
    play_mode: str = "CLASSIC",
    replace_session_id: int | None = None,
    prompt_pack_id: int | None = None,
) -> GameSession:
    """Start a game. Rooms are started by their owner; private chats by either.

    The game has no planned length. It keeps dealing turns around the table
    until somebody ends it — the same rule the room itself follows.

    A matched room no longer starts a game by itself. Two strangers dropped
    straight into a turn have to perform before they have said hello; letting
    them talk first and start when they want is the difference between a game
    and an interrogation.
    """
    conversation = Conversation.objects.select_for_update().get(pk=conversation.pk)
    if conversation.is_system:
        raise DomainError("system_conversation_read_only", "امکان شروع بازی در گفت‌وگوی سیستم وجود ندارد.", 403)
    from apps.ai_players.services import assert_session_open
    assert_session_open(conversation.pk)
    chat_services.active_participant(user, conversation.id)
    if conversation.status == "CLOSED":
        raise DomainError("room_closed", "این روم بسته شده است.", 410)

    friends = friend_pair(conversation)
    if not is_owner(user, conversation) and not friends:
        raise DomainError("not_room_owner", "فقط میزبان یا دوستت در چت دونفره می‌تواند بازی را شروع کند.", 403)
    if play_mode not in ("CLASSIC", "DEEP_TALK"):
        raise DomainError("invalid_mode", "حالت بازی نامعتبر است.")
    if prompt_pack_id is not None:
        from apps.billing.models import InventoryGrant
        if not InventoryGrant.objects.filter(user=user, item_id=prompt_pack_id, snapshot__kind="PACK").exists():
            raise DomainError("pack_not_owned", "این بستهٔ سؤال در مجموعهٔ تو نیست.", 403)
    staged = prompt_pack_id is None and Prompt.objects.filter(
        stage__isnull=False, is_active=True, review_status=PromptReviewStatus.APPROVED, pack__isnull=True,
    ).exists()
    if staged and category:
        raise DomainError("stage_category", "در بازی مرحله‌ای، سؤال‌ها از مرحلهٔ فعلی انتخاب می‌شوند.")
    if play_mode == "DEEP_TALK":
        if not friends:
            raise DomainError("friends_only", "بازی جسورانه فقط در چت دونفره با دوستت فعال است.", 403)
        players = list(User.objects.filter(pk__in=chat_services.participant_user_ids(conversation.pk)))
        if not _can_play_deep(conversation, players):
            raise DomainError("deep_not_allowed", "امکان شروع این بازی با این بازیکن وجود ندارد.", 403)
        category, max_intensity = Category.BOLD if conversation.is_daring else "", 3
        categories = [category] if category else [Category.FUNNY, Category.BOLD]
        if not staged and not Prompt.objects.filter(type=PromptType.TRUTH, category__in=categories,
            pack_id=prompt_pack_id, is_active=True, review_status=PromptReviewStatus.APPROVED, intensity__lte=3, min_players__lte=2).exists():
            raise DomainError("no_prompts", "هنوز سؤال خصوصی یا جسورانهٔ تأییدشده‌ای برای این حالت نداریم.", 409)

    running = active_session(conversation.id)
    if running:
        if replace_session_id != running.pk:
            raise DomainError("game_running", "یک بازی در جریان است؛ برای جایگزینی آن دوباره تأیید کن.", 409)
    elif replace_session_id is not None:
        raise DomainError("game_changed", "وضعیت بازی تغییر کرده؛ دوباره تلاش کن.", 409)

    player_ids = chat_services.participant_user_ids(conversation.id)
    if len(player_ids) < MIN_PLAYERS:
        raise DomainError(
            "not_enough_players", "برای شروع بازی حداقل دو نفر لازم است.", 409
        )
    if prompt_pack_id is not None:
        players = list(User.objects.filter(pk__in=player_ids))
        if any(p.age is None or p.age < 18 or not p.is_active for p in players):
            raise DomainError("pack_not_allowed", "بسته‌های ویژه برای بازیکنان بزرگسال هستند.", 403)
        if not Prompt.objects.filter(pack_id=prompt_pack_id, is_active=True, review_status="APPROVED",
                intensity__lte=max_intensity, min_players__lte=len(player_ids)).filter(Q(category=category) if category else Q()).exists():
            raise DomainError("pack_not_ready", "این بسته با تنظیمات فعلی سؤال آماده ندارد.", 409)

    progress = stages.previous_progress(conversation, player_ids) if staged else {}
    if staged:
        category = ""
        bank = Prompt.objects.filter(
            stage=progress["stage"], pack__isnull=True, is_active=True, review_status="APPROVED",
            min_players__lte=len(player_ids),
        )
        if play_mode == "DEEP_TALK":
            bank = bank.filter(type=PromptType.TRUTH)
        if not bank.exists():
            raise DomainError("no_prompts", "این مرحله هنوز سؤال تأییدشده ندارد.", 409)
    if running:
        end_game(running, "restarted")
    random.shuffle(player_ids)

    session = GameSession.objects.create(
        conversation=conversation,
        turn_order=player_ids,
        category=category,
        play_mode=play_mode,
        max_intensity=max(1, min(3, max_intensity)),
        started_by=user,
        prompt_pack_id=prompt_pack_id,
        **progress,
    )

    logger.info(
        "game.started",
        extra={
            "event": "game.started",
            "session_id": session.pk,
            "conversation_id": str(conversation.id),
            "players": len(player_ids),
        },
    )

    # Everyone at the table gets the day, not just whoever pressed start.
    for player in User.objects.filter(pk__in=player_ids):
        player.record_play()

    announcement = "بازی شروع شد!"
    if play_mode == "DEEP_TALK":
        announcement = "بازی جسورانه شروع شد. هر سؤالی رو که دوست نداشتی، رد کن 😉"
    chat_services.post_system_message(
        conversation, announcement, meta={"game": "started", "session_id": session.pk, "play_mode": play_mode}
    )
    _open_turn(session)
    return session


def _open_turn(session: GameSession) -> Turn:
    player_id = session.turn_order[session.turn_index % len(session.turn_order)]
    turn = Turn.objects.create(
        session=session,
        player_id=player_id,
        index=session.turn_index,
        status=TurnStatus.CHOOSING,
    )
    if session.play_mode == "DEEP_TALK":
        try:
            _assign_prompt(turn, PromptType.TRUTH)
        except DomainError as error:
            if error.code not in ("no_prompts", "prompts_exhausted"):
                raise
            chat_services.post_system_message(session.conversation, "سؤال‌های تازهٔ این گفت‌وگو تمام شد؛ می‌توانید چت را ادامه بدهید یا بازی جدیدی شروع کنید.")
    transaction.on_commit(lambda: _publish(session, turn))
    return turn


@transaction.atomic
def select_stage(user: User, conversation_id, turn_id: int, target: int):
    from apps.ai_players.services import assert_session_open
    if not Conversation.objects.select_for_update().filter(pk=conversation_id).exists():
        raise DomainError("room_not_found", "گفتگو پیدا نشد.", 404)
    chat_services.active_participant(user, conversation_id)
    assert_session_open(conversation_id)
    session = active_session(conversation_id)
    turn = current_turn(session) if session else None
    if not turn or turn.pk != turn_id or not turn.is_open:
        raise DomainError("stale_stage", "نوبت عوض شد. دوباره امتحان کن.", 409)
    turn.session = session
    stages.select(session, user, target, turn.status == TurnStatus.CHOOSING)
    if turn.status == TurnStatus.CHOOSING and session.play_mode == "DEEP_TALK":
        _assign_prompt(turn, PromptType.TRUTH)
    transaction.on_commit(lambda: _publish(session, turn))


@transaction.atomic
def choose(user: User, turn_id: int, choice: str) -> Turn:
    turn = _require_own_turn(user, turn_id, TurnStatus.CHOOSING)

    if choice not in (PromptType.TRUTH, PromptType.DARE):
        raise DomainError("bad_choice", "انتخاب نامعتبر است.")

    if turn.session.play_mode == "DEEP_TALK" and choice != PromptType.TRUTH:
        raise DomainError("bad_choice", "در بازی جسورانه فقط سؤال مطرح می‌شود.")
    _assign_prompt(turn, choice)
    transaction.on_commit(lambda: _publish(turn.session, turn))
    return turn


def _assign_prompt(turn: Turn, choice: str) -> None:
    session = turn.session
    prompt = _pick_prompt(session, choice)

    turn.choice = choice
    turn.prompt = prompt
    turn.status = TurnStatus.ANSWERING
    turn.version += 1
    turn.save(update_fields=["choice", "prompt", "status", "version"])

    # The prompt is a message, so it sits in the same scroll as the replies it
    # provokes rather than in a separate panel beside them.
    chat_services.post_message(
        conversation=session.conversation,
        sender=None,
        body=prompt.text,
        message_type=MessageType.GAME_PROMPT,
        meta={
            "prompt_id": prompt.pk,
            "stage": session.stage,
            "stage_title": session.get_stage_display() if session.stage else "",
            "turn_id": turn.pk,
            "player_id": turn.player_id,
            "choice": choice,
            "intensity": prompt.intensity,
            "play_mode": session.play_mode,
            "category": prompt.category,
        },
    )



@transaction.atomic
def answer(user: User, turn_id: int, body: str) -> Turn:
    turn = _require_own_turn(user, turn_id, TurnStatus.ANSWERING)

    body = (body or "").strip()
    if not body:
        raise DomainError("empty_answer", "پاسخ خالی است.")

    session = turn.session
    message, _ = chat_services.post_message(
        conversation=session.conversation,
        sender=user,
        body=body,
        message_type=MessageType.GAME_ANSWER,
        meta={"turn_id": turn.pk, "choice": turn.choice},
    )

    record_answer(turn, message)
    return turn


def record_answer(turn: Turn, message) -> None:
    """Called within the conversation lock and transaction by both send paths."""
    session = turn.session
    turn.answer_message = message
    turn.status = TurnStatus.CONFIRMING
    turn.version += 1
    turn.save(update_fields=["answer_message", "status", "version"])

    logger.info(
        "game.answered",
        extra={"event": "game.answered", "session_id": session.pk, "turn_id": turn.pk},
    )

    transaction.on_commit(lambda: _publish(session, turn))


@transaction.atomic
def confirm(user: User, turn_id: int) -> Turn:
    """Vouch that the player did what was asked.

    The owner's word is enough on its own; anyone else counts towards the
    majority. The answerer cannot confirm their own turn, which is the only
    rule here that needs stating.
    """
    turn = _require_turn(turn_id)
    session = turn.session

    if turn.status != TurnStatus.CONFIRMING:
        raise DomainError("wrong_turn_state", "این کار در این مرحله ممکن نیست.", 409)
    if turn.player_id == user.pk:
        raise DomainError("cannot_confirm_own", "نوبت خودتان را نمی‌توانید تأیید کنید.", 403)

    chat_services.active_participant(user, session.conversation_id)
    TurnConfirmation.objects.get_or_create(turn=turn, user=user)

    owner_decided = is_owner(user, session.conversation)
    enough = turn.confirmations.count() >= required_confirmations(session, turn)

    if owner_decided or enough:
        _close_turn(turn, TurnStatus.DONE, confirmed=True)
    else:
        transaction.on_commit(lambda: _publish(session, turn))

    return turn


@transaction.atomic
def skip(user: User, turn_id: int) -> Turn:
    """The player gives up their own turn. Nobody else has to agree."""
    turn = _require_turn(turn_id)
    if turn.player_id != user.pk:
        raise DomainError("not_your_turn", "نوبت شما نیست.", 403)
    if turn.status not in (TurnStatus.CHOOSING, TurnStatus.ANSWERING):
        raise DomainError("wrong_turn_state", "این کار در این مرحله ممکن نیست.", 409)

    return _close_turn(turn, TurnStatus.SKIPPED, "رد کرد.")


@transaction.atomic
def force_next(user: User, turn_id: int) -> Turn:
    """The owner moves the game on regardless of what the turn is waiting for.

    This is the valve that replaces the timers. Someone stopped replying, or
    the room simply wants to move — with no clock to do it, a person has to,
    and it is the owner.
    """
    turn = _require_turn(turn_id)
    session = turn.session

    if not is_owner(user, session.conversation):
        raise DomainError("not_room_owner", "فقط سازنده‌ی روم می‌تواند نوبت را رد کند.", 403)
    if not turn.is_open:
        raise DomainError("wrong_turn_state", "این نوبت بسته شده است.", 409)

    answered = turn.answer_message_id is not None
    return _close_turn(
        turn,
        TurnStatus.DONE if answered else TurnStatus.SKIPPED,
        "" if answered else "رد شد.",
    )


def _close_turn(turn: Turn, status: str, verb: str = "", *, confirmed: bool = False) -> Turn:
    turn.status = status
    turn.version += 1
    turn.save(update_fields=["status", "version"])

    if verb:
        name = turn.player.display_name or turn.player.username
        chat_services.post_system_message(
            turn.session.conversation,
            f"نوبت {name} {verb}",
            meta={"turn_id": turn.pk, "game": "skipped"},
        )

    stages.advance(turn.session, confirmed and bool(turn.answer_message_id))
    _advance(turn.session)
    return turn


def _advance(session: GameSession) -> Turn | None:
    """Open the next turn. There is no finish line.

    A game used to stop once everyone had taken their rounds, which meant the
    software decided when people were done talking. Now the only things that
    end a game are somebody ending it and the room emptying out below two
    players — the same shape as every other rule here, where nothing expires
    on its own and no clock overrules the people playing.
    """
    session.turn_index += 1
    session.save(update_fields=["turn_index", *stages.PROGRESS_FIELDS] if session.stage else ["turn_index"])

    if len(session.turn_order) < MIN_PLAYERS:
        end_game(session, "not_enough_players")
        return None

    return _open_turn(session)


@transaction.atomic
def end_game(session: GameSession, reason: str) -> None:
    if session.status == SessionStatus.ENDED:
        return

    session.status = SessionStatus.ENDED
    session.ended_at = timezone.now()
    session.ended_reason = reason
    session.save(update_fields=["status", "ended_at", "ended_reason"])

    Turn.objects.filter(
        session=session,
        status__in=(TurnStatus.CHOOSING, TurnStatus.ANSWERING, TurnStatus.CONFIRMING),
    ).update(status=TurnStatus.DONE)

    logger.info(
        "game.ended",
        extra={"event": "game.ended", "session_id": session.pk, "reason": reason},
    )

    # There is no "completed" any more — a game only ends because somebody
    # ended it or because the room ran out of players, and the line in the
    # chat should say which.
    notice = {
        "stopped": "بازی تمام شد.",
        "not_enough_players": "بازی متوقف شد — نفر کافی نمانده.",
    }.get(reason, "بازی متوقف شد.")

    chat_services.post_system_message(
        session.conversation,
        notice,
        meta={"game": "ended", "reason": reason},
    )
    transaction.on_commit(lambda: _publish(session, None))


@transaction.atomic
def stop_game(user: User, conversation_id) -> None:
    Conversation.objects.select_for_update().get(pk=conversation_id)
    participant = chat_services.active_participant(user, conversation_id)
    session = active_session(conversation_id)
    if session is None:
        raise DomainError("no_game", "بازی فعالی وجود ندارد.", 404)
    if not is_owner(user, participant.conversation) and not friend_pair(participant.conversation):
        raise DomainError("not_room_owner", "فقط میزبان یا دوستت در چت دونفره می‌تواند بازی را متوقف کند.", 403)
    end_game(session, "stopped")


# ---------------------------------------------------------------------------
# Departures
# ---------------------------------------------------------------------------


@transaction.atomic
def on_participant_left(conversation_id, user_id: int) -> None:
    """A player leaving is a defined transition, not an exception.

    With no deadlines, a player who walks out mid-turn would otherwise stall
    the game indefinitely — so their turn closes immediately. Their departure
    also lowers the confirmation threshold, which can be enough to release a
    turn that was already waiting.
    """
    session = active_session(conversation_id)
    if session is None or user_id not in session.turn_order:
        return

    turn = current_turn(session)
    remaining = [pid for pid in session.turn_order if pid != user_id]
    if turn and turn.is_open and remaining:
        # The absolute index is also the turn's unique history key. Rotate the
        # shorter circle so the current player (or their successor on leave)
        # retains the right position without renumbering any turn.
        if turn.player_id == user_id:
            position = session.turn_order.index(user_id)
            offset = position - (session.turn_index + 1)
        else:
            offset = remaining.index(turn.player_id) - session.turn_index
        offset %= len(remaining)
        remaining = remaining[offset:] + remaining[:offset]
    session.turn_order = remaining
    session.save(update_fields=["turn_order"])

    if len(session.turn_order) < MIN_PLAYERS:
        end_game(session, "not_enough_players")
        return

    if turn is None or not turn.is_open:
        _publish_later(session)
        return

    if turn.player_id == user_id:
        _close_turn(turn, TurnStatus.SKIPPED, "ترک کرد.")
        return

    # Someone who had already confirmed may have left, or the threshold may
    # simply have dropped below what is already recorded.
    TurnConfirmation.objects.filter(turn=turn, user_id=user_id).delete()
    if (
        turn.status == TurnStatus.CONFIRMING
        and turn.confirmations.count() >= required_confirmations(session, turn)
    ):
        _close_turn(turn, TurnStatus.DONE, confirmed=True)
    else:
        _publish_later(session)
