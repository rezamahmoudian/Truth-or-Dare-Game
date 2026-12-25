from rest_framework import serializers, status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.ai_players.models import AISettings
from apps.core.errors import DomainError
from apps.matchmaking import services
from apps.matchmaking.models import MatchMode
from apps.matchmaking.payloads import mode_payload, ticket_payload
from apps.users.payloads import person_payload


class ModeListView(APIView):
    """The home screen's contents.

    Returned from the database so a new mode is a row, not an app release.
    """

    permission_classes = [IsAuthenticated]

    def get(self, request) -> Response:
        return Response(_modes_for(request.user))


def _modes_for(user) -> list[dict]:
    from datetime import timedelta

    from django.conf import settings
    from django.db.models import Count
    from django.utils import timezone

    from apps.billing.wallets import wallet_snapshot
    from apps.matchmaking.models import MatchTicket

    # Loading the lobby should not create or lock a wallet for every free user.
    credit_available = wallet_snapshot(user)["available"] if settings.MONETIZATION_ENABLED else 0
    modes = list(MatchMode.objects.filter(is_active=True, is_ai=False))
    usage = dict(MatchTicket.objects.filter(
        user=user, uses_credit=False, mode_id__in=[m.pk for m in modes if m.daily_limit],
        quota_consumed_at__gte=timezone.now() - timedelta(hours=24),
    ).values("mode_id").annotate(total=Count("id")).values_list("mode_id", "total"))
    sizes = services.queue_sizes()
    return [
        mode_payload(
            mode,
            remaining=services.remaining_today(user, mode, usage=usage),
            credit_available=credit_available,
            queue_size=sizes.get((mode.size_min, mode.size_max, mode.is_daring), 0),
        )
        for mode in modes
    ]


class LobbyView(APIView):
    """Everything the home screen needs, in one call.

    The screen shows modes, queue health, an online count and a row of people
    who are around — four requests on the most-opened screen in the app, or
    one.
    """

    permission_classes = [IsAuthenticated]

    def get(self, request) -> Response:
        from apps.ai_players.services import available
        online, count = services.lobby_presence()
        ai = AISettings.load().public_payload()
        ai["fallback_enabled"] = ai["fallback_enabled"] and available()
        return Response(
            {
                "modes": _modes_for(request.user),
                "ai_settings": ai,
                "online_count": count,
                "active_people": [
                    person_payload(user) for user in services.recently_active(request.user, online=online)
                ],
            }
        )


class MatchView(APIView):
    permission_classes = [IsAuthenticated]
    throttle_scope = "match"

    def get_throttles(self):
        # Status recovery must not consume the quota for joining/leaving.
        self.throttle_scope = "match_status" if self.request.method == "GET" else "match"
        return super().get_throttles()

    def get(self, request) -> Response:
        raw_id = request.query_params.get("ticket_id")
        ticket_id = serializers.IntegerField(min_value=1).run_validation(raw_id) if raw_id is not None else None
        return Response(services.status(request.user, ticket_id=ticket_id) or {"state": "IDLE"})

    def post(self, request) -> Response:
        mode_key = str(request.data.get("mode") or "")
        if not mode_key:
            raise DomainError("mode_required", "حالت بازی را انتخاب کنید.")
        if MatchMode.objects.filter(key=mode_key, is_ai=True).exists() and request.data.get("ai_consent") is not True:
            raise DomainError("ai_consent_required", "برای شروع، دکمهٔ شروع بازی را بزن.", 400)

        ticket = services.enqueue(request.user, mode_key, ai_consent=request.data.get("ai_consent") is True,
                                  use_credit=request.data.get("use_credit") is True,
                                  allow_ai_fallback=request.data.get("allow_ai_fallback", True) is True)
        return Response(
            ticket_payload(ticket), status=status.HTTP_201_CREATED
        )

    def delete(self, request) -> Response:
        raw_id = request.query_params.get("ticket_id")
        ticket_id = serializers.IntegerField(min_value=1).run_validation(raw_id) if raw_id is not None else None
        ticket = services.cancel(request.user, ticket_id=ticket_id)
        if ticket is not None and ticket.state == "MATCHED":
            return Response(ticket_payload(ticket))
        return Response(status=status.HTTP_204_NO_CONTENT)
