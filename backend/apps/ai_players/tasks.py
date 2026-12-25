import random
import uuid
from datetime import datetime, timedelta

from celery import shared_task
from django.conf import settings
from django.db import transaction
from django.utils import timezone

from apps.chat import services as chat
from apps.chat.models import Conversation, Message, MessageType
from apps.core.errors import DomainError
from apps.game import services as game
from apps.game.models import TurnStatus

from . import client, services
from .models import AIConversation, AIRequest

# Register the probe on the same workers that produce replies.
from .readiness import mark_unavailable, probe_ticket  # noqa: F401


@shared_task(ignore_result=True)
def recover_pending():
    """Close timed AI rooms and redeliver lost queue notifications."""
    for conversation_id in AIConversation.objects.filter(
        expires_at__lte=timezone.now(), conversation__status="ACTIVE"
    ).values_list("pk", flat=True)[:100]:
        services.expire_session(conversation_id)
    for request_id, deliver_at in AIRequest.objects.filter(
        status="READY", deliver_at__lte=timezone.now()
    ).values_list("pk", "deliver_at")[:100]:
        services.schedule_delivery(request_id, deliver_at)
    if services.available():
        for conversation_id in services.pending_ids():
            services.dispatch(conversation_id)
        services.recover_silent_confirmations()


def _load(conversation_id):
    return (AIConversation.objects.select_related("persona__user", "human", "conversation")
            .select_for_update(of=("self",)).filter(pk=conversation_id).first())


@shared_task(ignore_result=True)
def respond(conversation_id):
    if not services.available():
        return
    with transaction.atomic():
        state = _load(conversation_id)
        now = timezone.now()
        if not state or state.revision <= state.handled_revision:
            return
        pending = AIRequest.objects.filter(conversation=state, status="READY").first()
        if pending:
            if pending.revision == state.revision:
                transaction.on_commit(lambda: services.schedule_delivery(pending.pk, pending.deliver_at))
                return
            # A new message supersedes the unsent draft. Rebuild one reply for the
            # entire burst rather than waiting out the old draft's typing delay.
            if str(state.lease) == pending.delivery_payload.get("lease"):
                state.lease = state.lease_until = None
                state.save(update_fields=["lease", "lease_until"])
            pending.status, pending.delivery_payload, pending.finished_at = "STALE", {}, now
            pending.save(update_fields=["status", "delivery_payload", "finished_at"])
        if (state.lease_until and state.lease_until > now) or (state.retry_at and state.retry_at > now):
            return
        state.conversation = Conversation.objects.select_for_update().get(pk=conversation_id)
        if not services.valid(state):
            state.handled_revision = state.revision
            state.save(update_fields=["handled_revision"])
            return
        action, signature, context = services.snapshot(state)
        if action in ("wait", "choose", "advance"):
            # The room lock makes the inspected turn and its transition atomic.
            # Game services notify the next revision only after commit.
            try:
                if action == "choose":
                    _choose_truth(state, signature[0])
                elif action == "advance":
                    game.confirm(state.persona.user, signature[0])
            except DomainError as exc:
                state.last_error = exc.code
            else:
                state.last_error = ""
            state.handled_revision = state.revision
            state.lease = state.lease_until = state.retry_at = None
            state.failures = 0
            state.save(update_fields=["handled_revision", "last_error", "lease", "lease_until", "retry_at", "failures"])
            return
        batch_ready_at = context.get("batch_ready_at")
        if batch_ready_at and datetime.fromisoformat(batch_ready_at) > now:
            transaction.on_commit(lambda: services.dispatch(
                conversation_id, eta=datetime.fromisoformat(batch_ready_at)))
            return
        try:
            with transaction.atomic():
                services.reserve_usage(state.human_id)
        except DomainError:
            if action == "confirm":
                game.confirm(state.persona.user, signature[0])
            state.handled_revision = state.revision
            state.last_error = "daily_limit"
            state.save(update_fields=["handled_revision", "last_error"])
            return
        token = uuid.uuid4()
        if state.retry_at is None:
            state.failures = 0
        AIRequest.objects.filter(conversation=state, status="STARTED").update(status="EXPIRED", finished_at=now)
        state.lease = token
        state.lease_until = now + timedelta(seconds=max(90, settings.AI_REQUEST_TIMEOUT * 2 + 15))
        state.save(update_fields=["lease", "lease_until", "failures"])
        revision = state.revision
        persona = state.persona
        persona_version = persona.updated_at
        allowed_actions = tuple(context.get("allowed_actions") or (action,))
        from .provider import configuration
        request = AIRequest.objects.create(conversation=state, revision=revision, model=configuration()["model"])

    review = (signature, context["latest_message_id"]) if action == "confirm" else None
    # No database transaction/row lock is held while waiting for the provider.
    try:
        reply, usage = client.generate(persona, context, action)
    except client.ProviderError as exc:
        mark_unavailable(exc.code)
        _failed(conversation_id, token, request.pk, revision, exc.code, exc.retryable, review)
        return

    try:
        with transaction.atomic():
            state = _load(conversation_id)
            if not state or state.lease != token:
                AIRequest.objects.filter(pk=request.pk).update(status="STALE", finished_at=timezone.now())
                return
            state.conversation = Conversation.objects.select_for_update().get(pk=conversation_id)
            fresh_action, fresh_signature, fresh_context = services.snapshot(state)
            fresh_allowed_actions = tuple(fresh_context.get("allowed_actions") or (fresh_action,))
            # A late network response must not answer a skipped turn, continue a
            # closed room or speak with an outdated persona definition.
            stale = (not services.valid(state) or state.revision != revision or signature != fresh_signature
                     or action != fresh_action
                     or allowed_actions != fresh_allowed_actions
                     or reply.get("action") not in allowed_actions
                     or state.persona.updated_at != persona_version
                     or context["latest_message_id"] != fresh_context["latest_message_id"])
            deliver_at = timezone.now() + timedelta(seconds=reply_delay_seconds(reply))
            payload = {} if stale else {
                "reply": reply, "signature": list(signature) if signature else None,
                "allowed_actions": list(allowed_actions),
                "latest_message_id": context["latest_message_id"],
                "persona_version": persona_version.isoformat(), "lease": str(token),
            }
            if stale:
                state.lease = state.lease_until = state.retry_at = None
            else:
                state.lease_until = deliver_at + timedelta(seconds=90)
            state.save(update_fields=["lease", "lease_until", "retry_at"])
            AIRequest.objects.filter(pk=request.pk).update(
                status="STALE" if stale else "READY", finished_at=timezone.now() if stale else None,
                deliver_at=None if stale else deliver_at, delivery_payload=payload,
                input_tokens=max(0, int(usage.get("input_tokens", 0))),
                output_tokens=max(0, int(usage.get("output_tokens", 0))),
            )
            if stale:
                transaction.on_commit(lambda: services.dispatch(conversation_id))
            else:
                transaction.on_commit(lambda: services.schedule_delivery(request.pk, deliver_at))
    except DomainError as exc:
        _failed(conversation_id, token, request.pk, revision, exc.code, False, review)


def reply_delay_seconds(reply):
    """Brief length-based pauses, capped at eight seconds after generation."""
    length = len(reply["text"].strip()) if reply["action"] != "choose" else 0
    base = min(7.0, 0.7 + length / 50)
    return round(min(8.0, base * random.uniform(0.85, 1.15)), 2)


@shared_task(ignore_result=True)
def deliver(request_id):
    request = AIRequest.objects.filter(pk=request_id, status="READY").first()
    if not request:
        return
    conversation_id = request.conversation_id
    try:
        with transaction.atomic():
            # Same lock order as generation: conversation state, then request.
            state = _load(conversation_id)
            request = AIRequest.objects.select_for_update().filter(pk=request_id, status="READY").first()
            if not request or request.deliver_at > timezone.now():
                return
            payload = request.delivery_payload
            owns_lease = bool(state and str(state.lease) == payload["lease"])
            stale = not owns_lease
            if owns_lease:
                state.conversation = Conversation.objects.select_for_update().get(pk=conversation_id)
                action, signature, context = services.snapshot(state)
                signature = list(signature) if signature else None
                allowed_actions = tuple(context.get("allowed_actions") or (action,))
                stale = (not services.valid(state) or state.revision != request.revision
                         or signature != payload["signature"]
                         or tuple(payload.get("allowed_actions") or (payload["reply"]["action"],)) != allowed_actions
                         or payload["reply"]["action"] not in allowed_actions
                         or context["latest_message_id"] != payload["latest_message_id"]
                         or state.persona.updated_at.isoformat() != payload["persona_version"])
                if not stale:
                    _apply(state, payload["reply"], signature, request.pk, context)
                    state.handled_revision = request.revision
                    state.failures = 0
                    state.last_error = ""
                state.lease = state.lease_until = state.retry_at = None
                state.save(update_fields=["handled_revision", "failures", "last_error", "lease", "lease_until", "retry_at"])
                if stale:
                    transaction.on_commit(lambda: services.dispatch(conversation_id))
            request.status = "STALE" if stale else "DONE"
            request.finished_at = timezone.now()
            request.delivery_payload = {}
            request.save(update_fields=["status", "finished_at", "delivery_payload"])
    except DomainError as exc:
        review = ((tuple(payload["signature"]), payload["latest_message_id"])
                  if "confirm" in payload.get("allowed_actions", []) else None)
        _failed(conversation_id, uuid.UUID(payload["lease"]), request_id,
                request.revision, exc.code, False, review)


@shared_task(ignore_result=True)
def continue_after_silence(conversation_id, revision):
    """Only the outstanding follow-up may release a silent human answer."""
    with transaction.atomic():
        state = _load(conversation_id)
        if (not state or state.revision != revision or state.handled_revision != revision
                or not state.discussion_due_at or state.discussion_due_at > timezone.now()):
            return
        state.conversation = Conversation.objects.select_for_update().get(pk=conversation_id)
        state.discussion_due_at = None
        state.save(update_fields=["discussion_due_at"])
        if not services.valid(state) or settings.AI_CONFIRMING_CHAT_TIMEOUT_SECONDS <= 0:
            return
        session = game.active_session(conversation_id)
        turn = game.current_turn(session) if session else None
        if (not turn or turn.status != TurnStatus.CONFIRMING or turn.player_id != state.human_id
                or not turn.answer_message_id):
            return
        # A human message may have committed just before its notify callback.
        latest = Message.objects.filter(
            conversation_id=conversation_id, id__gt=turn.answer_message_id,
            sender__isnull=False, is_deleted=False,
        ).order_by("-id").first()
        if (latest and latest.sender_id == state.persona.user_id and latest.type == MessageType.TEXT
                and latest.meta.get("turn_id") == turn.pk):
            game.confirm(state.persona.user, turn.pk)


def _choose_truth(state, turn_id):
    actor = state.persona.user
    try:
        game.choose(actor, turn_id, "TRUTH")
    except DomainError as exc:
        if exc.code not in ("no_prompts", "prompts_exhausted"):
            raise
        chat.post_system_message(
            state.conversation, "سؤال حقیقت تازه‌ای برای این بازی باقی نمانده؛ نوبت رد شد.",
            meta={"game": "prompts_exhausted"},
        )
        game.skip(actor, turn_id)


def _apply(state, reply, signature, request_id, context):
    actor = state.persona.user
    action = reply["action"]
    if action == "answer":
        game.answer(actor, signature[0], reply["text"])
    elif action == "choose":
        _choose_truth(state, signature[0])
    elif action in ("chat", "confirm"):
        discussion = "follow_ups_remaining" in context
        text = reply["text"].strip()
        # A final message may acknowledge the player, never invite a reply
        # just as the server deals the next question.
        closing = (action == "confirm" and context.get("history") and text
                   and "?" not in text and "؟" not in text)
        if action == "chat" or closing:
            meta = {"ai_generated": True}
            if discussion:
                meta["turn_id"] = signature[0]
            message, _ = chat.post_message(
                conversation=state.conversation, sender=actor, body=reply["text"],
                client_id=f"ai-{request_id.hex}", meta=meta,
            )
        if action == "confirm":
            game.confirm(actor, signature[0])
        elif action == "chat" and discussion and settings.AI_CONFIRMING_CHAT_TIMEOUT_SECONDS > 0:
            due_at = message.created_at + timedelta(seconds=settings.AI_CONFIRMING_CHAT_TIMEOUT_SECONDS)
            state.discussion_due_at = due_at
            state.save(update_fields=["discussion_due_at"])
            transaction.on_commit(lambda: services.schedule_silence_continuation(state.pk, state.revision, due_at))


def _failed(conversation_id, token, request_id, revision, code, retryable, review=None):
    with transaction.atomic():
        AIRequest.objects.filter(pk=request_id).update(status="FAILED", error_code=code,
                                                      finished_at=timezone.now(), delivery_payload={})
        state = _load(conversation_id)
        if not state or state.lease != token:
            return
        state.failures += 1
        state.lease = state.lease_until = None
        if retryable and state.failures < 3:
            state.retry_at = timezone.now() + timedelta(seconds=5 * state.failures)
        else:
            state.handled_revision = revision
            state.retry_at = None
            # Keep diagnostics in the database without posting a chat message.
        state.last_error = code
        state.save()
        # Optional discussion must not strand an answered turn on a terminal
        # provider error. Check both the turn and any new human message first.
        if review and state.retry_at is None and state.revision == revision:
            state.conversation = Conversation.objects.select_for_update().get(pk=conversation_id)
            if services.valid(state):
                action, signature, context = services.snapshot(state)
                if action == "confirm" and (signature, context["latest_message_id"]) == review:
                    game.confirm(state.persona.user, signature[0])
