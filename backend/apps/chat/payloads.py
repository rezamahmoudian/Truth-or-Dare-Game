"""Wire formats.

Plain dict builders rather than DRF serializers, used by both the REST views
and the WebSocket consumer. The point is that a message fetched from history
and a message pushed over the socket are byte-for-byte the same shape — if the
two paths had separate serializers they would drift, and the client would need
to handle both.
"""

from collections import defaultdict

from apps.chat.models import Conversation, Message
from apps.users.models import User


def user_payload(user: User | None) -> dict | None:
    if user is None:
        return None
    return {
        "vip": user.vip,
        "id": user.pk,
        "username": user.username,
        "display_name": user.display_name,
        "avatar": user.avatar,
        "avatar_url": user.avatar_url,
        "is_ai": user.is_ai,
    }


def _meta_id(message: Message, key: str) -> int:
    try:
        return int((message.meta or {}).get(key) or 0)
    except (ValueError, TypeError):
        return 0


def _feedback_for(messages, viewer):
    """One aggregate per page. Never put a viewer's vote on a shared event."""
    from django.db.models import Count, Max, Q

    from apps.game.models import PromptFeedback, PromptFeedbackValue, Turn

    prompts = {m.pk: _meta_id(m, "prompt_id") for m in messages if m.type == "GAME_PROMPT"}
    legacy = {m.pk: _meta_id(m, "turn_id") for m in messages if m.pk in prompts and not prompts[m.pk]}
    if legacy:
        turns = dict(Turn.objects.filter(pk__in=legacy.values()).values_list("pk", "prompt_id"))
        prompts.update({pk: turns.get(turn) for pk, turn in legacy.items()})
    if not prompts:
        return {}
    annotations = {
        "positive_count": Count("id", filter=Q(value=PromptFeedbackValue.POSITIVE)),
        "negative_count": Count("id", filter=Q(value=PromptFeedbackValue.NEGATIVE)),
    }
    if viewer is not None:
        annotations["user_value"] = Max("value", filter=Q(user=viewer))
    counts = {
        row.pop("prompt_id"): row
        for row in PromptFeedback.objects.filter(prompt_id__in=set(prompts.values()))
        .order_by().values("prompt_id").annotate(**annotations)
    }
    return {
        pk: {"positive_count": 0, "negative_count": 0, "user_value": None, **counts.get(pid, {})}
        for pk, pid in prompts.items() if pid
    }


def history_payload(messages: list[Message], viewer: User) -> list[dict]:
    from apps.billing.vip import hydrate

    hydrate(message.sender for message in messages if message.sender_id)
    feedback = _feedback_for(messages, viewer)
    return [message_payload(message, viewer, feedback=feedback) for message in messages]


def message_payload(message: Message, viewer: User | None = None, *, feedback=None) -> dict:
    reactions: defaultdict[str, list[int]] = defaultdict(list)
    # This is a query unless the caller prefetched `reactions` — history does,
    # and `post_message` primes an empty cache for the message it just wrote.
    for reaction in message.reactions.all():
        reactions[reaction.emoji].append(reaction.user_id)

    meta = dict(message.meta or {})
    if message.type == "GAME_PROMPT":
        if feedback is None:
            feedback = _feedback_for([message], viewer)
        if message.pk in feedback:
            meta["feedback"] = feedback[message.pk]

    return {
        "id": message.pk,
        "conversation_id": str(message.conversation_id),
        "type": message.type,
        "body": "" if message.is_deleted else message.body,
        "attachment": (
            {**message.attachment_info, "url": f"/conversations/{message.conversation_id}/messages/{message.pk}/attachment/"}
            if message.attachment and not message.is_deleted else None
        ),
        "sender": user_payload(message.sender),
        "reply_to_id": message.reply_to_id,
        "client_id": message.client_id,
        "meta": meta,
        "created_at": message.created_at.isoformat(),
        "is_deleted": message.is_deleted,
        "reactions": dict(reactions),
    }


def conversation_payload(
    conversation: Conversation,
    *,
    unread_count: int = 0,
    participants: list[User] | None = None,
) -> dict:
    from apps.billing.vip import hydrate
    participants = hydrate(participants or [])
    return {
        "id": str(conversation.id),
        "type": conversation.type,
        "status": conversation.status,
        "code": conversation.code,
        "owner_id": conversation.owner_id,
        "max_players": conversation.max_players,
        "is_daring": conversation.is_daring,
        "is_system": conversation.is_system,
        "created_at": conversation.created_at.isoformat(),
        "last_message_at": (
            conversation.last_message_at.isoformat()
            if conversation.last_message_at
            else None
        ),
        "last_message_preview": conversation.last_message_preview,
        "unread_count": unread_count,
        "participants": [user_payload(u) for u in (participants or [])],
    }
