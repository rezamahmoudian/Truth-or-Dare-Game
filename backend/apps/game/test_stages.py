from datetime import date
from io import StringIO
from unittest.mock import patch

from django.core.management import call_command
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from apps.chat import services as chat
from apps.chat.models import Conversation, Participant
from apps.core.errors import DomainError
from apps.game import services as game
from apps.game.models import Prompt, Stage
from apps.game.stages import ANSWERS_PER_STAGE
from apps.users.models import Friendship, User


@override_settings(AI_PLAYERS_ENABLED=False, CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}})
class StageTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("seed_prompts", stdout=StringIO())
        cls.a, cls.b, cls.outsider = [
            User.objects.create_user(username=f"stage-{i}", display_name=f"player{i}", birth_date=date(1997, 1, 1))
            for i in range(3)
        ]
        cls.room = Conversation.objects.create(type="ROOM", owner=cls.a, max_players=3, code="ABCDEF")
        for player in (cls.a, cls.b):
            Participant.objects.create(conversation=cls.room, user=player)

    def setUp(self):
        self.client = APIClient()
        self.url = f"/api/conversations/{self.room.pk}/game/"
        for target in ["apps.chat.broadcast.to_users", "apps.chat.broadcast.to_conversation"]:
            mock = patch(target)
            mock.start()
            self.addCleanup(mock.stop)
        self.session = game.start_game(self.a, self.room)

    def turn(self):
        return game.current_turn(self.session)

    def progress(self):
        return game.state_of(self.room.pk)["session"]["stages"]

    def select(self, player, target, status=200, turn_id=None):
        self.client.force_authenticate(player)
        response = self.client.patch(self.url, {"target": target, "turn_id": turn_id or self.turn().pk}, format="json")
        self.assertEqual(response.status_code, status, response.data)
        return response.data

    def complete(self, expected, choice="TRUTH"):
        turn = self.turn()
        player = turn.player
        other = self.a if player == self.b else self.b
        if not turn.prompt_id:
            turn = game.choose(player, turn.pk, choice)
        self.assertEqual(turn.prompt.stage, expected)
        self.assertEqual(turn.prompt.type, choice)
        self.assertEqual(turn.prompt.review_status, "APPROVED")
        self.assertTrue(turn.prompt.is_active)
        chat.post_message(conversation=self.room, sender=player, body="یک پاسخ", client_id=f"answer-{turn.pk}")
        game.confirm(other, turn.pk)
        return turn.prompt_id

    def test_entire_journey_with_real_seed_and_consent(self):
        for n in range(1, 7):
            self.assertEqual(self.progress()["current"], n)
            self.select(self.a, n + 1, 409)
            for score in range(ANSWERS_PER_STAGE):
                self.assertEqual(self.progress()["score"], score)
                self.complete(n, "DARE" if score % 2 else "TRUTH")
        self.assertEqual(self.progress()["unlocked"], 7)
        self.assertEqual(self.progress()["current"], 6)
        self.select(self.a, 7)
        self.select(self.a, 7)
        self.assertEqual(self.progress()["consents"], [self.a.pk])
        self.complete(6)
        self.select(self.b, 7)
        self.assertEqual(self.progress()["current"], 7)
        for i in range(6):
            self.complete(7, "DARE" if i % 2 else "TRUTH")
        self.assertEqual(self.progress()["unlocked"], 7)
        self.select(self.a, 2)
        self.assertEqual(self.progress()["consents"], [])
        self.complete(2)

    def test_no_unlock_by_force_skip_or_invalid_request(self):
        self.select(self.outsider, 1, 403)
        self.select(self.a, 8, 400)
        turn = self.turn()
        game.skip(turn.player, turn.pk)
        self.select(self.a, 1, 409, turn.pk)
        turn = self.turn()
        game.choose(turn.player, turn.pk, "TRUTH")
        game.answer(turn.player, turn.pk, "جواب")
        game.force_next(self.a, turn.pk)
        self.assertEqual(self.progress()["score"], 0)

    def test_replay_is_pinned_until_resume_and_rolls_over_only_after_exhaustion(self):
        for _ in range(ANSWERS_PER_STAGE):
            self.complete(1)
        self.complete(2)
        self.select(self.b, 1)
        size = Prompt.objects.filter(stage=1, type="DARE", is_active=True, review_status="APPROVED").count()
        shown = [self.complete(1, "DARE") for _ in range(size + 1)]
        self.assertEqual(len(set(shown[:-1])), size)
        self.assertNotEqual(shown[-2], shown[-1])
        self.assertEqual(self.progress()["score"], 1)
        self.select(self.a, 2)
        self.complete(2)
        self.assertEqual(self.progress()["score"], 2)
        game.stop_game(self.a, self.room.pk)
        self.session = game.start_game(self.a, self.room)
        self.assertEqual(self.progress()["current"], 2)
        self.assertEqual(self.progress()["score"], 2)

    def test_switch_during_deep_talk_waits_for_the_next_prompt(self):
        self.room.max_players = 2
        self.room.save()
        Friendship.objects.create(from_user=self.a, to_user=self.b, status="ACCEPTED")
        self.session = game.start_game(self.b, self.room, play_mode="DEEP_TALK", replace_session_id=self.session.pk)
        for _ in range(ANSWERS_PER_STAGE):
            self.complete(1)
        turn = self.turn()
        selected = self.select(self.a, 1)
        self.assertEqual(selected["turn"]["id"], turn.pk)
        self.assertEqual(selected["session"]["stages"]["queued"], 1)
        self.complete(2)
        self.assertEqual(self.turn().prompt.stage, 1)
        self.assertEqual(self.turn().status, "ANSWERING")
        self.assertIsNone(self.progress()["queued"])

    def test_adult_checks_and_reentry(self):
        self.session.unlocked_stage = Stage.XXX
        self.session.save(update_fields=["unlocked_stage"])
        self.b.birth_date = date.today().replace(year=date.today().year - 15)
        self.b.save()
        self.select(self.a, 7, 403)
        self.b.birth_date = date(1997, 1, 1)
        self.b.save()
        self.select(self.a, 7)
        self.select(self.b, 7)
        with self.assertRaises(DomainError):
            chat.join_by_code(self.outsider, self.room.code)
        self.complete(7)
        self.session = game.start_game(self.a, self.room, replace_session_id=self.session.pk)
        self.assertEqual(self.progress()["current"], 6)
        self.assertFalse(self.progress()["consents"])
        chat.join_by_code(self.outsider, self.room.code)
        participant = chat.active_participant(self.outsider, self.room.pk)
        self.assertGreater(participant.cleared_before_id, 0)
        self.select(self.a, 7, 409)
        self.session = game.start_game(self.a, self.room, replace_session_id=self.session.pk)
        self.assertEqual(self.progress()["unlocked"], 1)

    def test_seed_keeps_moderation_edits(self):
        prompt = Prompt.objects.filter(stage=1).first()
        prompt.stage = 5
        prompt.is_active = False
        prompt.save()
        call_command("seed_prompts", stdout=StringIO())
        prompt.refresh_from_db()
        self.assertEqual(prompt.stage, 5)
        self.assertFalse(prompt.is_active)

    def test_live_and_reconnected_clients_receive_identical_selection(self):
        self.session.unlocked_stage = Stage.PRIVATE
        self.session.save(update_fields=["unlocked_stage"])
        with patch("apps.chat.broadcast.to_users") as send, self.captureOnCommitCallbacks(execute=True):
            snapshot = self.select(self.b, 2)
        recipients, event, state = send.call_args.args
        self.assertCountEqual(recipients, [self.a.pk, self.b.pk])
        self.assertEqual(event, "game.state")
        self.assertEqual(state["session"]["stages"], snapshot["session"]["stages"])
        self.client.force_authenticate(self.a)
        self.assertEqual(self.client.get(self.url).data, state)

    def test_withdrawal_cancels_queued_last_stage(self):
        self.session.unlocked_stage = Stage.XXX
        self.session.save(update_fields=["unlocked_stage"])
        turn = self.turn()
        game.choose(turn.player, turn.pk, "TRUTH")
        self.select(self.a, 7)
        self.select(self.b, 7)
        self.assertEqual(self.progress()["queued"], 7)
        self.select(self.a, 1)
        self.assertFalse(self.progress()["consents"])
        self.assertIsNone(self.progress()["queued"])
        game.skip(turn.player, turn.pk)
        self.assertEqual(self.progress()["current"], 1)

    def test_manage_stage_without_modifying_category_or_review(self):
        self.a.is_superuser = self.a.is_staff = True
        self.a.save()
        self.client.force_login(self.a)
        prompt = Prompt.objects.filter(stage=1).first()
        from django.urls import reverse
        url = reverse("admin:game_prompt_quick_review")
        for target in [3, 9]:
            self.client.post(url, {"review_action": f"STAGE:{prompt.pk}", f"stage_{prompt.pk}": str(target)})
            prompt.refresh_from_db()
            self.assertEqual(prompt.stage, 3)
            self.assertEqual(prompt.review_status, "APPROVED")
