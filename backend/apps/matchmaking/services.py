"""Matchmaking.

Matching runs in one place — a Celery task guarded by a Redis lock — rather
than in each client or in parallel workers. Two users independently concluding
they matched each other produces split rooms, which is miserable to reproduce
and trivial to prevent by serialising the decision.
"""

import heapq
import logging
from collections import Counter, defaultdict
from datetime import timedelta
from itertools import batched

from django.conf import settings
from django.db import transaction
from django.db.models import Count
from django.utils import timezone

from apps.chat import broadcast
from apps.chat import services as chat_services
from apps.chat.models import (
    Conversation,
    ConversationStatus,
    ConversationType,
    Participant,
)
from apps.core.errors import DomainError
from apps.core.locking import lock_players
from apps.matchmaking.lock import redis_lock
from apps.matchmaking.models import OPPOSITE_GENDER, MatchMode, MatchTicket, TicketState
from apps.matchmaking.payloads import ticket_payload
from apps.users.models import Block, User

logger = logging.getLogger("ft.match")

LOCK_KEY = "mm:lock"


# ---------------------------------------------------------------------------
# Queue membership
# ---------------------------------------------------------------------------


def active_ticket(user: User) -> MatchTicket | None:
    return (
        MatchTicket.objects.filter(user=user, state=TicketState.QUEUED)
        .select_related("mode")
        .first()
    )


def used_today(user: User, mode: MatchMode) -> int:
    since = timezone.now() - timedelta(hours=24)
    return MatchTicket.objects.filter(
        user=user, mode=mode, quota_consumed_at__gte=since, uses_credit=False,
    ).count()


def remaining_today(user: User, mode: MatchMode, *, usage=None) -> int | None:
    if mode.requires_premium and not mode.is_ai:
        return 0
    if not mode.daily_limit:
        return None
    used = used_today(user, mode) if usage is None else usage.get(mode.pk, 0)
    return max(0, mode.daily_limit - used)


@transaction.atomic
def enqueue(user: User, mode_key: str, *, ai_consent: bool = False, use_credit: bool = False, allow_ai_fallback: bool = True) -> MatchTicket:
    # Admission/cancellation/matching serialize by user, then conversation,
    # ticket, and finally wallets (ascending user id). Financial writers never
    # acquire an application lock after taking a wallet lock.
    lock_players([user.pk])
    mode = MatchMode.objects.filter(key=mode_key, is_active=True).first()
    if mode is None:
        raise DomainError("mode_not_found", "این حالت بازی موجود نیست.", 404)

    if mode.is_ai:
        if not ai_consent:
            raise DomainError("ai_consent_required", "شروع بازی را تأیید کن.", 400)
        from apps.ai_players.services import assert_available, eligible_personas
        assert_available(user)
        if mode.size_min != 2 or mode.size_max != 2:
            raise DomainError("ai_mode_invalid", "این حالت از بازی باید دونفره باشد.", 409)
        personas = eligible_personas(user)
        if mode.target_gender:
            personas = personas.filter(gender=mode.target_gender)
        if not personas.exists():
            raise DomainError("ai_no_persona", "فعلاً شخصیت فعالی برای بازی پیدا نشد.", 503)

    if not user.is_onboarded:
        raise DomainError("profile_incomplete", "اول پروفایلت رو کامل کن.", 409)
    if user.age is not None and user.age < mode.min_age:
        raise DomainError("too_young", "این حالت برای سن شما نیست.", 403)

    want_gender = mode.target_gender
    if mode.is_daring:
        if mode.is_ai or mode.size_min != 2 or mode.size_max != 2:
            raise DomainError("invalid_mode", "بازی جسورانه باید دونفره باشد.", 409)
        if user.is_ai or not user.is_active or (user.age or 0) < 18 or user.gender not in OPPOSITE_GENDER:
            raise DomainError("daring_not_allowed", "بازی جسورانه برای افراد ۱۸ سال به بالاست.", 403)
        want_gender = OPPOSITE_GENDER[user.gender]

    existing = active_ticket(user)
    # Reconnecting to the same search must not mint another ticket.
    if existing and existing.mode_id == mode.pk:
        return existing

    from apps.billing import wallets
    from apps.matchmaking import quota
    # Starting a new search ends the unsettled participation in earlier games.
    # Lock every affected room first, then every affected wallet in stable order.
    conversations = list(Conversation.objects.select_for_update().filter(
        pk__in=MatchTicket.objects.filter(user=user, state=TicketState.MATCHED,
            quota_consumed_at__isnull=True, quota_closed_at__isnull=True).values("conversation_id")
    ).order_by("pk"))
    exhausted = remaining_today(user, mode) == 0
    wallet_users = {user.pk} if exhausted or (existing and existing.uses_credit) else set()
    wallet_users.update(MatchTicket.objects.filter(conversation__in=conversations,
        uses_credit=True, quota_consumed_at__isnull=True, quota_closed_at__isnull=True).values_list("user_id", flat=True))
    for user_id in sorted(wallet_users):
        wallets.locked_wallet(user_id)
    for conversation in conversations:
        quota.close_pending(conversation.pk)
    needs_credit = exhausted and not mode.is_ai
    if exhausted:
        if mode.is_ai or wallets.wallet_snapshot(user)["available"] == 0 and not existing:
            raise DomainError("daily_limit", "سهمیهٔ رایگان تمام شده و اعتبار آزادی نداری.", 429)
        if not use_credit:
            raise DomainError("credit_confirmation_required", "برای این جستجو یک اعتبار رزرو می‌شود؛ تأیید کن.", 409)
    if existing:
        cancel(user, notify=False)

    from apps.ai_players.models import AISettings
    from apps.ai_players.services import available

    fallback_at = None
    if (allow_ai_fallback and mode.allow_ai_fallback and not needs_credit and not mode.is_ai
            and mode.size_min == mode.size_max == 2 and (user.age or 0) >= 18 and not user.is_ai and available()):
        fallback_at = timezone.now() + timedelta(seconds=AISettings.load().fallback_delay_seconds)
    ticket = MatchTicket.objects.create(
            user=user,
            mode=mode,
            my_gender=user.gender,
            want_gender=want_gender,
            size_min=mode.size_min,
            size_max=mode.size_max,
            category=mode.category,
            uses_credit=needs_credit,
            funding_expires_at=(timezone.now() + timedelta(seconds=settings.MATCH_FUNDING_HOLD_SECONDS)
                                if needs_credit or mode.daily_limit else None),
            ai_consent=ai_consent,
            ai_fallback_at=fallback_at,
    )
    if needs_credit:
        wallets.reserve_credit(user=user, ticket_id=ticket.pk)

    logger.info(
        "mm.enqueue",
        extra={"event": "mm.enqueue", "user_id": user.pk, "mode": mode.key},
    )
    _notify(ticket, "mm.queued")
    return ticket


@transaction.atomic
def cancel(user: User, *, notify: bool = True, ticket_id: int | None = None) -> MatchTicket | None:
    lock_players([user.pk])
    rows = MatchTicket.objects.filter(user=user)
    rows = rows.filter(pk=ticket_id) if ticket_id is not None else rows.filter(state=TicketState.QUEUED)
    ticket = rows.select_for_update(of=("self",)).select_related("mode").first()
    if ticket is None:
        return
    if ticket.state != TicketState.QUEUED:
        return ticket
    ticket.state = TicketState.CANCELLED
    ticket.save(update_fields=["state"])
    if ticket.uses_credit:
        from apps.billing.wallets import release_credit
        release_credit(user=user, ticket_id=ticket.pk, reason="لغو جستجو")
    logger.info("mm.cancel", extra={"event": "mm.cancel", "user_id": user.pk})
    if notify:
        _notify(ticket, "mm.cancelled")
    return ticket


def status(user: User, *, ticket_id: int | None = None) -> dict | None:
    # Recover the exact pending search when a match event was missed. Never
    # return an arbitrary old match, and never expose another user's ticket.
    ticket = (MatchTicket.objects.filter(pk=ticket_id, user=user).select_related("mode").first()
              if ticket_id is not None else active_ticket(user))
    if ticket is None:
        return None
    return ticket_payload(
        ticket,
        waited=_waited(ticket),
        queue_size=_queue_size(ticket) if ticket.state == TicketState.QUEUED else 0,
    )


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _waited(ticket: MatchTicket) -> int:
    return int((timezone.now() - ticket.created_at).total_seconds())


def _queue_size(ticket: MatchTicket) -> int:
    """How many people are waiting for a room of the same shape.

    Shown to the user because a silent waiting screen reads as broken; a number
    that moves reads as a queue.
    """
    if ticket.mode.is_ai:
        return 0
    return MatchTicket.objects.filter(
        state=TicketState.QUEUED,
        mode__is_ai=False,
        mode__is_daring=ticket.mode.is_daring,
        size_min=ticket.size_min,
        size_max=ticket.size_max,
    ).count()


def queue_sizes() -> dict[tuple[int, int, bool], int]:
    """How many people are waiting, grouped by the shape of room they want."""
    rows = (
        MatchTicket.objects.filter(state=TicketState.QUEUED, mode__is_ai=False)
        .values("size_min", "size_max", "mode__is_daring")
        .annotate(total=Count("id"))
    )
    return {(row["size_min"], row["size_max"], row["mode__is_daring"]): row["total"] for row in rows}


def lobby_presence():
    """Share short-lived candidate IDs only. Recheck blocks and visibility per viewer."""
    from random import sample

    from django.core.cache import cache

    from apps.billing.models import ItemUse, VIPSpotlight
    from apps.chat.presence import app_online_ids

    key = "lobby:online-sample:v1"
    snapshot = cache.get(key)
    if snapshot is not None:
        return snapshot
    ids = app_online_ids()
    count = online_count(ids)
    if len(ids) <= 256:
        return ids, count

    now = timezone.now()
    # Include current spotlight owners before sampling ordinary players.
    featured = set(VIPSpotlight.objects.filter(
        starts_at__lte=now, ends_at__gt=now, subscription__revoked_at__isnull=True,
    ).values_list("subscription__user_id", flat=True))
    featured.update(ItemUse.objects.filter(ends_at__gt=now).values_list("user_id", flat=True))
    candidates = set(sample(ids, 256)) | featured.intersection(ids)
    snapshot = (list(candidates), count)
    cache.set(key, snapshot, timeout=2)
    return snapshot


def recently_active(viewer: User, limit: int = 12, *, online=None) -> list[User]:
    """Random sample of people with a live app socket, excluding blocked pairs.

    Guests without a finished profile are skipped — a row of blank avatars
    makes the app look emptier than it is, not fuller.
    """
    from django.db.models import Exists, OuterRef

    from apps.billing.models import ItemUse, VIPSpotlight
    from apps.billing.vip import hydrate
    from apps.chat.presence import app_online_ids
    now = timezone.now()
    spotlight = VIPSpotlight.objects.filter(subscription__user_id=OuterRef("pk"),
        starts_at__lte=now, ends_at__gt=now, subscription__revoked_at__isnull=True,
        subscription__starts_at__lte=now, subscription__ends_at__gt=now)
    eligible = (
        User.objects.filter(is_active=True, is_ai=False, pk__in=app_online_ids() if online is None else online)
        .exclude(pk=viewer.pk)
        .exclude(pk__in=viewer.blocks_made.values_list("blocked_id", flat=True))
        .exclude(pk__in=viewer.blocks_received.values_list("blocker_id", flat=True))
        .exclude(gender="").filter(birth_date__isnull=False)
        .exclude(display_name="")
    )
    # At most two highlighted slots: ordinary users keep the remaining places.
    paid_spotlight = ItemUse.objects.filter(user_id=OuterRef("pk"), ends_at__gt=now)
    highlighted = list(eligible.annotate(featured=Exists(spotlight) | Exists(paid_spotlight)).filter(featured=True).order_by("?")[:min(2, limit)])
    others = list(eligible.exclude(pk__in=[u.pk for u in highlighted]).order_by("?")[:max(0, limit - len(highlighted))])
    for user in highlighted:
        user._spotlight = True
    return hydrate(highlighted + others)


def online_count(online=None) -> int:
    from apps.chat.presence import app_online_ids
    return User.objects.filter(is_active=True, is_ai=False, pk__in=app_online_ids() if online is None else online).count()


def _notify(ticket: MatchTicket, event: str, extra: dict | None = None) -> None:
    payload = ticket_payload(
        ticket, waited=_waited(ticket), queue_size=_queue_size(ticket)
    )
    payload.update(extra or {})
    transaction.on_commit(lambda: broadcast.to_users([ticket.user_id], event, payload))


def _effective_want_gender(ticket: MatchTicket) -> str:
    return "" if ticket.widened and not ticket.uses_credit else ticket.want_gender


def _effective_category(ticket: MatchTicket) -> str:
    return "" if ticket.widened and not ticket.uses_credit else ticket.category


def _compatible(a: MatchTicket, b: MatchTicket) -> bool:
    if a.mode.is_ai or b.mode.is_ai:
        return False
    if (a.size_min, a.size_max) != (b.size_min, b.size_max):
        return False

    if a.mode.is_daring or b.mode.is_daring:
        return (a.mode.is_daring and b.mode.is_daring
                and a.want_gender == b.my_gender and b.want_gender == a.my_gender
                and OPPOSITE_GENDER.get(a.my_gender) == b.my_gender)

    cat_a, cat_b = _effective_category(a), _effective_category(b)
    if cat_a and cat_b and cat_a != cat_b:
        return False

    # Each side's filter has to be satisfied by the other. "Play with a girl"
    # and "play with a boy" are the same match seen from two directions, which
    # is why gender lives on the ticket rather than the queue.
    want_a, want_b = _effective_want_gender(a), _effective_want_gender(b)
    wants_met = (not want_a or want_a == b.my_gender) and (
        not want_b or want_b == a.my_gender
    )
    return wants_met


def _blocked_pairs(user_ids: list[int]) -> set[tuple[int, int]]:
    pairs = set()
    for blocker, blocked in Block.objects.filter(
        blocker_id__in=user_ids, blocked_id__in=user_ids
    ).values_list("blocker_id", "blocked_id"):
        pairs.add((blocker, blocked))
        pairs.add((blocked, blocker))
    return pairs


def _recent_partners(user_ids: list[int]) -> dict[int, set[int]]:
    """Who each user has just played with.

    Being handed the same stranger twice in a row makes the pool feel tiny even
    when it is not, so recent partners are skipped while anyone else is
    available.
    """
    cutoff = timezone.now() - timedelta(
        minutes=settings.MATCH_RECENT_PARTNER_MINUTES
    )
    members = defaultdict(set)
    for conversation_id, user_id in Participant.objects.filter(
        user_id__in=user_ids, conversation__created_at__gte=cutoff
    ).values_list("conversation_id", "user_id"):
        members[conversation_id].add(user_id)

    partners: dict[int, set[int]] = defaultdict(set)
    for group in members.values():
        for user_id in group:
            partners[user_id] |= group - {user_id}
    return partners


def _active_partners(user_ids: list[int]) -> dict[int, set[int]]:
    """Who is currently sharing an open conversation with each user.

    A live chat is already a relationship between these players. If both of
    them start another search while keeping that chat open, treating them as
    strangers would match them straight back together and create a confusing
    duplicate game. Only active participants count; someone who has left the
    conversation can be matched again.
    """
    members = defaultdict(set)
    rows = Participant.objects.filter(
        conversation__status__in=(ConversationStatus.WAITING, ConversationStatus.ACTIVE),
        left_at__isnull=True,
        user_id__in=user_ids,
    ).values_list("conversation_id", "user_id")
    for conversation_id, user_id in rows:
        members[conversation_id].add(user_id)

    partners: dict[int, set[int]] = defaultdict(set)
    for group in members.values():
        for user_id in group:
            partners[user_id] |= group - {user_id}
    return partners


# ---------------------------------------------------------------------------
# The matcher
# ---------------------------------------------------------------------------


def run_matcher() -> dict:
    """One pass over the queue. Returns a small summary for logging."""
    with redis_lock(LOCK_KEY) as acquired:
        if not acquired:
            return {"skipped": "locked"}
        return _match_once()


def _match_once() -> dict:
    from apps.matchmaking.quota import expire_pending
    expire_pending()
    tickets = list(
        MatchTicket.objects.filter(state=TicketState.QUEUED)
        .select_related("mode", "user")
        .order_by("created_at", "pk")
    )
    if not tickets:
        return {"queued": 0}

    from apps.ai_players.services import fallback_enabled

    fallback = fallback_enabled()
    expired = _expire_stale(tickets, fallback=fallback)
    tickets = [t for t in tickets if t.state == TicketState.QUEUED]

    from apps.ai_players.services import match_ticket
    ai_matched = sum(match_ticket(t) for t in tickets if t.mode.is_ai)
    tickets = [t for t in tickets if not t.mode.is_ai]

    newly_widened = _widen_ids(tickets)
    widened = len(newly_widened)

    proposed = _form_groups(tickets)
    limit = settings.MATCH_MAX_GROUPS_PER_TICK
    groups = [group for group in proposed[:limit] if _commit_group(group) is not None]
    # A deferred human pair must not be split by AI fallback on this tick.
    reserved = {t.pk for group in proposed for t in group}

    matched_ids = {t.pk for group in groups for t in group}
    # Only due tickets need the transactional AI checks. The client already
    # ticks its clock locally and polls for recovery. Push changes, not ticks.
    now = timezone.now()
    if fallback:
        for ticket in tickets:
            if (ticket.pk not in reserved and ticket.mode.allow_ai_fallback and ticket.ai_fallback_at
                    and ticket.ai_fallback_at <= now and not ticket.uses_credit
                    and match_ticket(ticket)):
                ai_matched += 1
    if newly_widened:
        sizes = queue_sizes()
        waiting = MatchTicket.objects.filter(
            pk__in=newly_widened, state=TicketState.QUEUED
        ).select_related("mode")
        updates = [
            (ticket.user_id, "mm.searching", ticket_payload(
                ticket, waited=_waited(ticket), fallback=fallback,
                queue_size=sizes.get((ticket.size_min, ticket.size_max, ticket.mode.is_daring), 0),
            )) for ticket in waiting
        ]
        transaction.on_commit(lambda: broadcast.to_many(updates))

    return {
        "queued": len(tickets),
        "matched": len(matched_ids) + ai_matched,
        "groups": len(groups),
        "deferred_groups": max(0, len(proposed) - limit),
        "widened": widened,
        "expired": expired,
    }


def _expire_stale(tickets: list[MatchTicket], *, fallback=None) -> int:
    from apps.ai_players.services import fallback_enabled
    from apps.billing.models import MatchCreditReservation, ReservationStatus
    if fallback is None:
        fallback = fallback_enabled()
    holds = {
        hold.ticket_id: hold
        for hold in MatchCreditReservation.objects.filter(
            ticket_id__in=[t.pk for t in tickets if t.uses_credit],
        ).select_related("entitlement")
    }
    count = 0
    free = []
    for ticket in tickets:
        limit = settings.MATCH_TICKET_TTL_SECONDS
        if fallback and ticket.mode.allow_ai_fallback and ticket.ai_fallback_at and not ticket.uses_credit:
            limit = max(limit, int((ticket.ai_fallback_at - ticket.created_at).total_seconds()) + 120)
        funding_ended = bool(ticket.funding_expires_at and ticket.funding_expires_at <= timezone.now())
        if ticket.uses_credit:
            reservation = holds.get(ticket.pk)
            funding_ended = funding_ended or not reservation or reservation.status != ReservationStatus.HELD or bool(
                reservation.entitlement.expires_at and reservation.entitlement.expires_at <= timezone.now())
        if _waited(ticket) < limit and not funding_ended:
            continue
        if not ticket.uses_credit:
            free.append(ticket)
            continue
        changed = _expire_ticket(ticket)
        if not changed:
            ticket.refresh_from_db()
            continue
        ticket.state = TicketState.EXPIRED
        # Naming a concrete alternative beats an apology: the group queue is
        # the one that always fills.
        _notify(ticket, "mm.expired", {"suggested_mode": "group"})
        count += 1
    for batch in batched(free, 200):
        count += _expire_free(batch)
    return count


@transaction.atomic
def _expire_free(tickets):
    """Expire a burst without one transaction and queue count per player."""
    lock_players(t.user_id for t in tickets)
    rows = MatchTicket.objects.select_for_update().filter(
        pk__in=[t.pk for t in tickets], uses_credit=False,
    ).order_by("pk")
    states = dict(rows.values_list("pk", "state"))
    ids = [pk for pk, state in states.items() if state == TicketState.QUEUED]
    MatchTicket.objects.filter(pk__in=ids).update(state=TicketState.EXPIRED)
    updates = []
    for ticket in tickets:
        state = states.get(ticket.pk, TicketState.CANCELLED)
        if state != TicketState.QUEUED:
            ticket.state = state
            continue
        ticket.state = TicketState.EXPIRED
        payload = ticket_payload(ticket, waited=_waited(ticket), fallback=False)
        updates.append((ticket.user_id, "mm.expired", {**payload, "suggested_mode": "group"}))
    transaction.on_commit(lambda: broadcast.to_many(updates))
    return len(ids)


@transaction.atomic
def _expire_ticket(ticket):
    lock_players([ticket.user_id])
    locked = MatchTicket.objects.select_for_update().get(pk=ticket.pk)
    if locked.state != TicketState.QUEUED:
        return False
    locked.state = TicketState.EXPIRED
    locked.save(update_fields=["state"])
    if locked.uses_credit:
        from apps.billing.wallets import release_credit
        release_credit(user=locked.user, ticket_id=locked.pk, reason="پایان مهلت جستجو")
    return True


def _widen_overdue(tickets: list[MatchTicket]) -> int:
    return len(_widen_ids(tickets))


def _widen_ids(tickets: list[MatchTicket]) -> list[int]:
    due = [t for t in tickets if not t.uses_credit and not t.widened and not t.mode.is_daring
           and _waited(t) >= t.mode.widen_after_seconds]
    if not due:
        return []
    ids = [t.pk for t in due]
    MatchTicket.objects.filter(pk__in=ids, state=TicketState.QUEUED).update(widened=True)
    for ticket in due:
        ticket.widened = True
    logger.info("mm.widened", extra={"event": "mm.widened", "count": len(ids)})
    return ids


def _priority_times(tickets):
    from apps.billing.vip import active_periods, benefits
    boosts = {period.user_id: benefits(period.benefits)["queue_priority_seconds"]
              for period in active_periods().filter(user_id__in=[t.user_id for t in tickets])}
    return {t.pk: t.created_at - timedelta(seconds=boosts.get(t.user_id, 0)) for t in tickets}


def _prioritise(tickets: list[MatchTicket], priority_times=None) -> list[MatchTicket]:
    """Oldest first, except the scarce side of the queue goes ahead.

    Gender-filtered modes are asymmetric in practice: one direction has far
    more demand than supply. Serving the under-supplied side first shortens the
    wait for the people whose presence makes those queues work at all.
    """
    counts = Counter(t.my_gender for t in tickets if t.my_gender)
    priority_times = priority_times if priority_times is not None else _priority_times(tickets)
    minority = min(counts, key=lambda g: counts[g]) if len(counts) > 1 else None
    return sorted(
        tickets,
        key=lambda t: (0 if minority and t.my_gender == minority else 1, priority_times[t.pk], t.created_at, t.pk),
    )


def _form_groups(tickets: list[MatchTicket]) -> list[list[MatchTicket]]:
    if not tickets:
        return []

    user_ids = [t.user_id for t in tickets]
    blocked = _blocked_pairs(user_ids)
    recent = _recent_partners(user_ids)
    active = _active_partners(user_ids)

    def allowed(a: MatchTicket, b: MatchTicket) -> bool:
        if (a.user_id, b.user_id) in blocked:
            return False
        if b.user_id in active.get(a.user_id, ()):
            return False
        # A recent partner is only refused while the ticket still has its
        # original constraints; once widened, playing again beats not playing.
        if not (a.widened or b.widened) and b.user_id in recent.get(a.user_id, ()):
            return False
        return _compatible(a, b)

    priority_times = _priority_times(tickets)
    ordered = _prioritise(tickets, priority_times)
    used: set[int] = set()
    groups: list[list[MatchTicket]] = []

    # Serve explicit two-player gender requests before unrestricted matches.
    # Keep the original gender preference even after widening: a suitable
    # arrival should go to that queue first. Remaining tickets can still use
    # the usual relaxed matching rules below.
    by_age = sorted(tickets, key=lambda t: (priority_times[t.pk], t.created_at, t.pk))
    def candidates(sequence):
        # Partition by every attribute used in _compatible. Each bucket is in
        # priority order. A missing gender need never scan the entire queue.
        def bucket(ticket):
            return (ticket.size_min, ticket.size_max, ticket.my_gender, ticket.mode.is_daring,
                    _effective_want_gender(ticket), _effective_category(ticket))

        pools = defaultdict(dict)
        ranks = {}
        for rank, ticket in enumerate(sequence):
            if ticket.pk not in used:
                pools[bucket(ticket)][ticket.pk] = ticket
                ranks[ticket.pk] = rank

        def eligible(seed, gender=None):
            buckets = []
            for key, pool in pools.items():
                if not pool or (gender and key[2] != gender):
                    continue
                if _compatible(seed, next(iter(pool.values()))):
                    buckets.append(pool.values())
            return heapq.merge(*buckets, key=lambda t: ranks[t.pk])

        def discard(ticket):
            pools[bucket(ticket)].pop(ticket.pk, None)

        return eligible, discard

    eligible, discard = candidates(by_age)
    for seed in by_age:
        if seed.pk in used or seed.mode.is_ai or not seed.want_gender or (seed.size_min, seed.size_max) != (2, 2):
            continue
        candidate = next((t for t in eligible(seed, seed.want_gender)
                          if t.pk != seed.pk and allowed(seed, t)), None)
        if candidate is not None:
            used.update((seed.pk, candidate.pk))
            discard(seed)
            discard(candidate)
            groups.append([seed, candidate])

    eligible, discard = candidates(ordered)
    for seed in ordered:
        if seed.pk in used:
            continue
        discard(seed)
        group = [seed]
        for candidate in eligible(seed):
            if len(group) >= seed.size_max:
                break
            if all(allowed(member, candidate) for member in group):
                group.append(candidate)

        full = len(group) >= seed.size_max
        # A group mode fills to its maximum when it can, but once the oldest
        # ticket has been relaxed, starting with the minimum beats waiting for
        # people who are not there.
        enough = len(group) >= seed.size_min and any(t.widened for t in group)

        if full or enough:
            for member in group:
                discard(member)
            used.update(t.pk for t in group)
            groups.append(group)

    return groups


@transaction.atomic
def _commit_group(group: list[MatchTicket]) -> Conversation | None:
    lock_players([t.user_id for t in group])
    locked = list(MatchTicket.objects.select_related("mode", "user").filter(pk__in=[t.pk for t in group]).order_by("pk"))
    if len(locked) != len(group) or any(t.state != TicketState.QUEUED for t in locked):
        return None
    group = locked
    if any(t.mode.is_daring and (len(group) != 2 or not t.valid_daring_player()) for t in group):
        return None
    # Revalidate fresh snapshots before opening a room.
    if any(not _compatible(a, b) for i, a in enumerate(group) for b in group[i + 1:]):
        return None
    ids = [t.user_id for t in group]
    if _blocked_pairs(ids):
        return None
    from apps.billing.models import MatchCreditReservation, ReservationStatus
    from apps.billing.wallets import locked_wallet, sync_wallet
    from apps.matchmaking.quota import close_pending
    # Expired funding cannot start another paid match. No locks are held here
    # on wallets; the authoritative check follows the conversation lock below.
    if any(t.funding_expires_at and t.funding_expires_at <= timezone.now() for t in group):
        return None
    mode = group[0].mode

    if len(group) == 2 and mode.size_max == 2:
        players = sorted(group, key=lambda t: t.created_at)
        conversation = chat_services.get_or_create_pair(
            players[0].user, players[1].user, room=True, is_daring=mode.is_daring,
        )
    else:
        conversation = Conversation.objects.create(
            type=ConversationType.ROOM,
            status=ConversationStatus.ACTIVE,
            code=Conversation.generate_code(),
            max_players=mode.size_max,
            # The longest-waiting player owns the room, so a matched room has a
            # close button belonging to someone from the moment it exists.
            # (group[0] is the seed of the grouping pass, which priority ordering
            # may have put first for being the scarce side — not for waiting
            # longest.)
            owner_id=min(group, key=lambda t: t.created_at).user_id,
        )
        Participant.objects.bulk_create(
            Participant(conversation=conversation, user_id=t.user_id) for t in group
        )

    list(MatchTicket.objects.select_for_update().filter(pk__in=[t.pk for t in group]).order_by("pk"))
    wallet_ids = {t.user_id for t in group if t.uses_credit}
    wallet_ids.update(MatchTicket.objects.filter(conversation=conversation, uses_credit=True,
        quota_closed_at__isnull=True, quota_consumed_at__isnull=True).values_list("user_id", flat=True))
    for user_id in sorted(wallet_ids):
        sync_wallet(locked_wallet(user_id), timezone.now())
    for ticket in group:
        if ticket.uses_credit and not MatchCreditReservation.objects.filter(ticket=ticket,
                status=ReservationStatus.HELD).exists():
            # Roll back room reactivation/creation as well as participant edits.
            transaction.set_rollback(True)
            return None
    close_pending(conversation.pk)
    MatchTicket.objects.filter(pk__in=[t.pk for t in group]).update(
        state=TicketState.MATCHED, conversation=conversation, matched_at=timezone.now()
    )

    names = "، ".join(t.user.display_name or t.user.username for t in group)
    chat_services.post_system_message(
        conversation,
        f"{names} وارد روم جسورانه شدند. بعد از قبول درخواست دوستی، هر دو می‌تونید از دکمهٔ «بازی» شروع کنید."
        if mode.is_daring else f"{names} به هم وصل شدند. اول سلام کنید — هر وقت آماده بودید بازی را شروع کنید.",
    )

    logger.info(
        "mm.matched",
        extra={
            "event": "mm.matched",
            "conversation_id": str(conversation.id),
            "mode": mode.key,
            "players": len(group),
        },
    )

    payload = {
        "conversation_id": str(conversation.id),
        "mode": mode.key,
        "player_ids": [t.user_id for t in group],
    }
    transaction.on_commit(
        lambda: broadcast.to_users([t.user_id for t in group], "mm.matched", payload)
    )
    return conversation
