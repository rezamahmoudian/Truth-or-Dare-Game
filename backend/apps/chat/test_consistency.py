from datetime import date, timedelta
from unittest.mock import patch

from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIClient

from apps.chat import services as chat
from apps.chat.models import Conversation, Message, Participant
from apps.game import services as game
from apps.game.models import GameSession, Prompt, PromptFeedback, Turn
from apps.matchmaking import services as mm
from apps.matchmaking.models import MatchMode, MatchTicket
from apps.moderation import services as moderation
from apps.users.models import User


@override_settings(AI_PLAYERS_ENABLED=False)
class ConsistencyTests(TestCase):
    def setUp(self):
        self.players = [
            User.objects.create_user(username=f"player{i}", gender="M", display_name=f"بازیکن {i}",
                                     birth_date=date(1990, 1, 1)) for i in range(3)
        ]
        self.a, self.b, self.c = self.players
        self.room = Conversation.objects.create(type="ROOM", status="WAITING", owner=self.a)
        Participant.objects.bulk_create([Participant(user=u, conversation=self.room) for u in self.players])
        self.client = APIClient()
        self.client.force_authenticate(self.a)
        self.url = f"/api/conversations/{self.room.pk}/"

    def test_departed_member_cannot_send_or_replay_by_room_id(self):
        from apps.core.errors import DomainError

        chat.post_message(conversation=self.room.pk, sender=self.a, body="hello", client_id="same")
        Participant.objects.filter(conversation=self.room, user=self.a).update(left_at=timezone.now())
        for key in ("same", "new"):
            with self.assertRaises(DomainError) as caught:
                chat.post_message(conversation=self.room.pk, sender=self.a, body="hello", client_id=key)
            self.assertEqual(caught.exception.code, "not_a_participant")
        self.assertEqual(self.room.messages.count(), 1)

    def test_room_close_payload_matches_committed_state(self):
        self.assertEqual(self.client.post(self.url + "close/").data["status"], "CLOSED")
        self.assertEqual(self.client.get(self.url).data["status"], "CLOSED")

    def test_block_retry(self):
        first = moderation.block(self.a, self.b.pk)
        self.assertEqual(first.pk, moderation.block(self.a, self.b.pk).pk)

    @patch("apps.chat.broadcast.to_users")
    def test_deleting_latest_refreshes_preview_without_erasing_audit(self, send):
        old, _ = chat.post_message(conversation=self.room, sender=self.a, body="old")
        last, _ = chat.post_message(conversation=self.room, sender=self.a, body="latest")
        moderation.delete_message(self.a, old.pk)
        self.room.refresh_from_db()
        self.assertEqual(self.room.last_message_preview, "latest")
        with self.captureOnCommitCallbacks(execute=True):
            moderation.delete_message(self.a, last.pk)
        self.room.refresh_from_db()
        last.refresh_from_db()
        self.assertEqual(last.body, "latest")
        self.assertNotIn("latest", self.room.last_message_preview)
        self.assertTrue(any(call.args[1] == "conv.updated" for call in send.call_args_list))

    def test_feedback_query_count_constant_and_vote_private(self):
        prompt = Prompt.objects.create(type="TRUTH", text="یک سؤال")
        PromptFeedback.objects.create(prompt=prompt, user=self.b, value="NEGATIVE")
        PromptFeedback.objects.create(prompt=prompt, user=self.a, value="POSITIVE")
        def read(count):
            Message.objects.bulk_create([
                Message(conversation=self.room, type="GAME_PROMPT", meta={"prompt_id": prompt.pk})
                for _ in range(count)
            ])
            with CaptureQueriesContext(connection) as ctx:
                rows = self.client.get(self.url + "messages/").data
            for row in rows:
                self.assertEqual(row["meta"]["feedback"], {
                    "positive_count": 1, "negative_count": 1, "user_value": "POSITIVE",
                })
            return len(ctx)
        self.assertEqual(read(1), read(20))

    def test_cyclic_order_survives_departures_and_preserves_turn_numbers(self):
        order = [u.pk for u in self.players]
        for turn_index in range(6):
            for leaving in order:
                with self.subTest(index=turn_index, leaving=leaving):
                    current = order[turn_index % 3]
                    session = GameSession.objects.create(conversation=self.room, turn_order=order,
                                                         turn_index=turn_index)
                    turn = Turn.objects.create(session=session, player_id=current, index=turn_index)
                    game.on_participant_left(self.room.pk, leaving)
                    if leaving != current:
                        game.skip(turn.player, turn.pk)
                    next_turn = game.current_turn(session)
                    expected = next(order[i % 3] for i in range(turn_index + 1, turn_index + 4)
                                    if order[i % 3] != leaving)
                    self.assertEqual(next_turn.player_id, expected)
                    self.assertEqual(next_turn.index, turn_index + 1)
                    session.delete()

    @override_settings(MATCH_TICKET_TTL_SECONDS=180)
    def test_disabled_ai_does_not_extend_existing_ticket(self):
        mode = MatchMode.objects.create(key="quick")
        ticket = mm.enqueue(self.a, mode.key)
        self.assertIsNone(ticket.ai_fallback_at)
        now = timezone.now()
        MatchTicket.objects.filter(pk=ticket.pk).update(
            created_at=now - timedelta(seconds=190), ai_fallback_at=now - timedelta(seconds=70))
        ticket.refresh_from_db()
        self.assertEqual(mm._expire_stale([ticket]), 1)

    def test_waiting_queue_queries_are_batched(self):
        mode = MatchMode.objects.create(key="girls", target_gender="F")
        users = User.objects.bulk_create([User(username=f"wait{i}") for i in range(30)])
        MatchTicket.objects.bulk_create([
            MatchTicket(user=user, mode=mode, my_gender="M", want_gender="F") for user in users
        ])
        with CaptureQueriesContext(connection) as ctx:
            self.assertEqual(mm._match_once()["matched"], 0)
        self.assertLess(len(ctx), 20)

    def test_free_expiry_skips_concurrent_cancellation_and_batches_events(self):
        mode = MatchMode.objects.create(key="quick")
        tickets = MatchTicket.objects.bulk_create([
            MatchTicket(user=u, mode=mode) for u in self.players
        ])
        MatchTicket.objects.filter(pk=tickets[0].pk).update(state="CANCELLED")
        with (
            patch("apps.chat.broadcast.to_many") as send,
            self.captureOnCommitCallbacks(execute=True),
            self.assertNumQueries(5),
        ):
            self.assertEqual(mm._expire_free(tickets), 2)
        send.assert_called_once()
        self.assertEqual({item[0] for item in send.call_args.args[0]}, {self.b.pk, self.c.pk})
        self.assertEqual(tickets[0].state, "CANCELLED")
