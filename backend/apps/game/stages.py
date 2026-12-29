"""Progress belongs to a game in this conversation. All writes run under its row lock."""

from apps.chat import services as chat
from apps.core.errors import DomainError
from apps.game.models import GameSession, Stage
from apps.users.models import User

ANSWERS_PER_STAGE = 4
PROGRESS_FIELDS = ("stage", "unlocked_stage", "stage_score", "queued_stage", "stage_consents")


def progress(session):
    if not session.stage:
        return None
    return {
        "current": session.stage,
        "unlocked": session.unlocked_stage,
        "score": session.stage_score,
        "goal": ANSWERS_PER_STAGE,
        "queued": session.queued_stage,
        "consents": session.stage_consents,
        "titles": Stage.labels,
    }


def previous_progress(conversation, players):
    # Never transfer progress to a different group or inherit permission for XXX.
    previous = GameSession.objects.filter(
        conversation=conversation, stage__isnull=False
    ).order_by("-pk").only("turn_order", "unlocked_stage", "stage_score").first()
    if previous and set(previous.turn_order) == set(players):
        return {
            "stage": min(previous.unlocked_stage, Stage.DEBATE),
            "unlocked_stage": previous.unlocked_stage,
            "stage_score": previous.stage_score,
        }
    return {"stage": Stage.ICE}


def adult_players(session):
    ids = chat.participant_user_ids(session.conversation_id)
    if set(ids) != set(session.turn_order):
        raise DomainError("stage_roster", "تعداد بازیکن‌ها عوض شده. یک بازی تازه شروع کنید.", 409)
    humans = set()
    for user in User.objects.filter(pk__in=ids).select_related("ai_persona"):
        persona = getattr(user, "ai_persona", None) if user.is_ai else None
        age = persona.age if persona and persona.is_active else user.age
        if not user.is_active or (age or 0) < 18:
            raise DomainError("stage_age", "این مرحله فقط برای بزرگسالان است.", 403)
        if not user.is_ai:
            humans.add(user.pk)
    return humans


def ensure_permission(session):
    if session.stage == Stage.XXX and adult_players(session) != set(session.stage_consents):
        raise DomainError("stage_consent", "برای ورود به این مرحله همه باید موافق باشند.", 403)


def select(session, user, target, choosing):
    if not session.stage or target not in Stage.values or target > session.unlocked_stage:
        raise DomainError("stage_locked", "این مرحله هنوز باز نشده.", 409)
    if user.pk not in session.turn_order:
        raise DomainError("not_playing", "فقط بازیکن‌ها می‌توانند مرحله را عوض کنند.", 403)

    if target == Stage.XXX:
        if session.stage == Stage.XXX and session.queued_stage:
            raise DomainError("stage_consent", "برای برگشت به XXX دوباره موافقت کنید.", 409)
        humans = adult_players(session)
        session.stage_consents = sorted(set(session.stage_consents) | {user.pk})
        if set(session.stage_consents) != humans:
            session.save(update_fields=["stage_consents"])
            return
    else:
        session.stage_consents = []

    # Keep the active question and its confirmations intact until the next deal.
    if choosing:
        session.stage = target
        session.queued_stage = None
    else:
        session.queued_stage = target if target != session.stage else None
    session.save(update_fields=["stage", "stage_consents", "queued_stage"])


def advance(session, confirmed):
    """Compute before the next turn. Persist together with turn_index."""
    if not session.stage:
        return
    if confirmed and session.stage == session.unlocked_stage and session.stage < Stage.XXX:
        session.stage_score += 1
        if session.stage_score >= ANSWERS_PER_STAGE:
            session.stage_score = 0
            session.unlocked_stage += 1
            # Unlocking is not consent. Keep playing stage six until all opt in.
            if session.unlocked_stage < Stage.XXX and not session.queued_stage:
                session.stage = session.unlocked_stage

    if session.queued_stage:
        session.stage = session.queued_stage
        session.queued_stage = None
        if session.stage != Stage.XXX:
            session.stage_consents = []
    if session.stage == Stage.XXX:
        try:
            ensure_permission(session)
        except DomainError:
            session.stage = Stage.DEBATE
            session.stage_consents = []
