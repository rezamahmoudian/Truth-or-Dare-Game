from datetime import date, timedelta
from unittest.mock import patch

from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from apps.chat import services as chat
from apps.chat.payloads import conversation_payload
from apps.core.errors import DomainError
from apps.game import services as game
from apps.game.models import GameSession, Prompt
from apps.matchmaking import services
from apps.matchmaking.models import MatchMode, MatchTicket
from apps.users import social
from apps.users.models import Block, Friendship, User


@override_settings(AI_PLAYERS_ENABLED=False)
class DaringTests(TestCase):
    def setUp(self):
        call_command("seed_match_modes")
        self.a, self.b, self.c = [
            User.objects.create_user(username=f"player{i}", gender=gender, display_name=f"player{i}",
                                     birth_date=date(1995, 1, 1))
            for i, gender in enumerate(["M", "F", "M"])
        ]
        self.client = APIClient()
        self.client.force_authenticate(self.a)

    @patch("apps.matchmaking.services.lobby_presence", return_value=([], 0))
    def test_lobby_hides_ai_and_separates_queues(self, _online):
        MatchMode.objects.create(key="ai-only", title="هم‌بازی تازه", is_ai=True, is_featured=True)
        services.enqueue(self.a, "deep")
        for modes in (self.client.get("/api/lobby/").data["modes"], self.client.get("/api/match-modes/").data):
            by_key = {row["key"]: row for row in modes}
            self.assertNotIn("ai-only", by_key)
            self.assertEqual(by_key["deep"]["title"], "بازی جسورانه")
            self.assertEqual(by_key["deep"]["subtitle"], "سوالات شخصی و جسورانه")
            self.assertEqual(by_key["deep"]["queue_size"], 1)
            self.assertEqual(by_key["quick"]["queue_size"], 0)

    def test_no_widening_or_cross_mode_pairing(self):
        first = services.enqueue(self.a, "deep")
        self.assertEqual(first.want_gender, "F")
        self.assertFalse(first.mode.allow_ai_fallback)
        services.enqueue(self.c, "deep")
        services.enqueue(self.b, "quick")
        MatchTicket.objects.update(created_at=timezone.now() - timedelta(seconds=40))
        self.assertEqual(services._match_once()["groups"], 0)
        first.refresh_from_db()
        self.assertFalse(first.widened)
        services.enqueue(self.b, "deep")
        self.assertEqual(services._match_once()["groups"], 1)
        first.refresh_from_db()
        self.assertTrue(conversation_payload(first.conversation)["is_daring"])
        self.assertFalse(GameSession.objects.exists())

    def test_age_and_current_profile_are_checked(self):
        self.c.birth_date = date.today() - timedelta(days=365 * 16)
        with self.assertRaises(DomainError):
            services.enqueue(self.c, "deep")
        pair = [services.enqueue(player, "deep") for player in (self.a, self.b)]
        User.objects.filter(pk=self.b.pk).update(gender="M")
        self.assertIsNone(services._commit_group(pair))

    def test_daring_requires_accepted_friendship_even_for_owner(self):
        pair = [services.enqueue(player, "deep") for player in (self.a, self.b)]
        room = services._commit_group(pair)
        self.assertTrue(chat.get_or_create_direct(self.a, self.b).is_daring)
        with self.assertRaises(DomainError):
            chat.join_by_code(self.c, room.code)
        url = f"/api/conversations/{room.pk}/game/"
        data = {"play_mode": "DEEP_TALK"}
        self.client.force_authenticate(self.b)
        self.assertEqual(self.client.post(url, data).status_code, 403)
        self.client.force_authenticate(self.a)
        self.assertEqual(self.client.post(url, data).status_code, 403)
        Friendship.objects.create(from_user=self.a, to_user=self.b, status="PENDING")
        self.assertEqual(self.client.post(url, data).status_code, 403)
        social.accept_request(self.b, self.a.pk)
        Prompt.objects.create(text="private", category="FUNNY", type="TRUTH", review_status="APPROVED", is_active=True)
        self.assertEqual(self.client.post(url, data).status_code, 409)
        bold = Prompt.objects.create(text="bold", category="BOLD", type="TRUTH", review_status="APPROVED", is_active=True)
        response = self.client.post(url, data)
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["turn"]["prompt"]["id"], bold.pk)
        game.end_game(GameSession.objects.get(), "restarted")
        with patch("apps.users.social.broadcast.to_users") as notify, self.captureOnCommitCallbacks(execute=True):
            social.remove(self.b, self.a.pk)
        notify.assert_called_once_with([self.b.pk, self.a.pk], "friend.removed", {})
        self.assertEqual(self.client.post(url, data).status_code, 403)
        normal = chat.get_or_create_pair(self.a, self.b, room=True)
        self.assertEqual(normal.pk, room.pk)
        self.assertFalse(normal.is_daring)
        self.assertEqual(self.client.post(url, data).status_code, 403)

    def test_recheck_before_play(self):
        Friendship.objects.create(from_user=self.b, to_user=self.a, status="ACCEPTED")
        room = services._commit_group([services.enqueue(player, "deep") for player in (self.a, self.b)])
        url = f"/api/conversations/{room.pk}/game/"
        data = {"play_mode": "DEEP_TALK"}
        User.objects.filter(pk=self.b.pk).update(gender="M")
        self.assertEqual(self.client.post(url, data).status_code, 403)
        User.objects.filter(pk=self.b.pk).update(gender="F")
        Block.objects.create(blocker=self.b, blocked=self.a)
        self.assertEqual(self.client.post(url, data).status_code, 403)
