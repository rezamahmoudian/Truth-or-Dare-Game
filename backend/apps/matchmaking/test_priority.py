from datetime import date, timedelta
from unittest.mock import patch

from django.conf import settings
from django.test import TestCase, override_settings
from django.utils import timezone

from apps.chat.models import Conversation, Participant
from apps.matchmaking import services
from apps.matchmaking.models import MatchMode, MatchTicket
from apps.users.models import Block, User


@override_settings(AI_PLAYERS_ENABLED=False)
class GenderQueuePriorityTests(TestCase):
    def setUp(self):
        self.quick = MatchMode.objects.create(key="quick-test", title="شروع سریع")
        self.girls = MatchMode.objects.create(key="girls-test", title="بازی با دختر", target_gender="F")
        self.boys = MatchMode.objects.create(key="boys-test", title="بازی با پسر", target_gender="M")
        self.broadcast = patch("apps.chat.broadcast.to_users").start()
        self.addCleanup(patch.stopall)

    def ticket(self, gender, mode, seconds=0, widened=False, **overrides):
        user = User.objects.create_user(
            username=f"priority-{User.objects.count()}", display_name="بازیکن",
            gender=gender, birth_date=date(1995, 1, 1),
        )
        ticket = MatchTicket.objects.create(
            user=user, mode=mode, my_gender=gender, want_gender=mode.target_gender,
            size_min=mode.size_min, size_max=mode.size_max, widened=widened, **overrides,
        )
        MatchTicket.objects.filter(pk=ticket.pk).update(created_at=timezone.now() - timedelta(seconds=seconds))
        ticket.refresh_from_db()
        return ticket

    def matched_together(self, first, second):
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual(first.state, "MATCHED")
        self.assertEqual(first.conversation_id, second.conversation_id)
        self.assertEqual(set(Participant.objects.filter(conversation_id=first.conversation_id)
                             .values_list("user_id", flat=True)), {first.user_id, second.user_id})

    @override_settings(CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}})
    def test_busy_lobby_samples_once_and_checks_blocks_on_every_request(self):
        viewer = self.ticket("M", self.quick).user
        other = self.ticket("F", self.quick).user
        ids = [other.pk, *range(100000, 100300)]
        with (
            patch("apps.chat.presence.app_online_ids", return_value=ids) as presence,
            patch("random.sample", return_value=ids[:256]),
        ):
            online, count = services.lobby_presence()
            self.assertEqual(count, 1)
            self.assertEqual(services.recently_active(viewer, online=online), [other])
            Block.objects.create(blocker=other, blocked=viewer)
            online, _ = services.lobby_presence()
            self.assertEqual(services.recently_active(viewer, online=online), [])
            presence.assert_called_once()

    @override_settings(MATCH_MAX_GROUPS_PER_TICK=1)
    def test_deferred_pairs_remain_queued_for_next_tick(self):
        for _ in range(4):
            self.ticket("M", self.quick)
        first = services._match_once()
        self.assertEqual(first["deferred_groups"], 1)
        self.assertEqual(first["matched"], 2)
        self.assertEqual(MatchTicket.objects.filter(state="QUEUED").count(), 2)
        self.assertEqual(services._match_once()["matched"], 2)
        self.assertEqual(Conversation.objects.count(), 2)

    def test_girl_in_quick_goes_to_gender_queue_before_older_quick_waiter(self):
        quick = self.ticket("M", self.quick, seconds=15)
        filtered = self.ticket("M", self.girls, seconds=10)
        girl = self.ticket("F", self.quick)
        result = services._match_once()
        self.matched_together(filtered, girl)
        quick.refresh_from_db()
        self.assertEqual(quick.state, "QUEUED")
        self.assertEqual(result["groups"], 1)

    def test_oldest_gender_request_wins_even_after_widening(self):
        quick = self.ticket("M", self.quick, seconds=70)
        oldest = self.ticket("M", self.girls, seconds=60)
        newer = self.ticket("M", self.girls, seconds=10)
        girl = self.ticket("F", self.quick)
        services._match_once()
        self.matched_together(oldest, girl)
        oldest.refresh_from_db()
        self.assertTrue(oldest.widened)
        self.assertNotEqual(newer.conversation_id, girl.conversation_id)
        self.assertNotEqual(quick.conversation_id, girl.conversation_id)

    def test_quick_matches_normally_without_gender_request(self):
        quick = self.ticket("M", self.quick, seconds=5)
        girl = self.ticket("F", self.quick)
        services._match_once()
        self.matched_together(quick, girl)

    def test_players_with_an_active_chat_are_not_matched_again(self):
        first = self.ticket("M", self.quick)
        second = self.ticket("F", self.quick)
        conversation = Conversation.objects.create(type="ROOM", status="ACTIVE")
        Participant.objects.bulk_create([
            Participant(conversation=conversation, user=first.user),
            Participant(conversation=conversation, user=second.user),
        ])

        result = services._match_once()

        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual(first.state, "QUEUED")
        self.assertEqual(second.state, "QUEUED")
        self.assertEqual(result["groups"], 0)

    def test_player_who_left_an_old_chat_can_be_matched_again(self):
        first = self.ticket("M", self.quick)
        second = self.ticket("F", self.quick)
        conversation = Conversation.objects.create(type="ROOM", status="ACTIVE")
        Participant.objects.bulk_create([
            Participant(conversation=conversation, user=first.user),
            Participant(conversation=conversation, user=second.user, left_at=timezone.now()),
        ])
        Conversation.objects.filter(pk=conversation.pk).update(
            created_at=timezone.now() - timedelta(minutes=settings.MATCH_RECENT_PARTNER_MINUTES + 1)
        )

        services._match_once()

        self.matched_together(first, second)

    def test_blocked_filtered_waiter_does_not_hold_up_quick_pair(self):
        quick = self.ticket("M", self.quick, seconds=15)
        filtered = self.ticket("M", self.girls, seconds=10)
        girl = self.ticket("F", self.quick)
        Block.objects.create(blocker=girl.user, blocked=filtered.user)
        services._match_once()
        self.matched_together(quick, girl)
        filtered.refresh_from_db()
        self.assertEqual(filtered.state, "QUEUED")

    def test_boy_queue_has_same_priority_and_both_filters_are_respected(self):
        quick = self.ticket("F", self.quick, seconds=15)
        filtered = self.ticket("F", self.boys, seconds=10)
        boy = self.ticket("M", self.girls)
        services._match_once()
        self.matched_together(filtered, boy)
        quick.refresh_from_db()
        self.assertEqual(quick.state, "QUEUED")

    def test_recent_or_incompatible_filtered_waiter_cannot_take_quick_arrival(self):
        for reason in ("recent", "category", "other_filter"):
            with self.subTest(reason=reason):
                quick = self.ticket("M", self.quick, seconds=15)
                filtered = self.ticket("M", self.girls, seconds=10, category="DEEP")
                girl = self.ticket("F", self.quick, category="DEEP")
                if reason == "recent":
                    room = Conversation.objects.create(type="ROOM")
                    Participant.objects.bulk_create([
                        Participant(conversation=room, user=filtered.user),
                        Participant(conversation=room, user=girl.user),
                    ])
                elif reason == "category":
                    MatchTicket.objects.filter(pk=girl.pk).update(category="BOLD")
                else:
                    # She is explicitly seeking a girl, so neither man can meet her filter.
                    MatchTicket.objects.filter(pk=girl.pk).update(want_gender="F")
                services._match_once()
                if reason == "other_filter":
                    girl.refresh_from_db()
                    self.assertEqual(girl.state, "QUEUED")
                else:
                    self.matched_together(quick, girl)
                MatchTicket.objects.filter(state="QUEUED").update(state="CANCELLED")

    def test_leftover_girls_still_match_quick_after_gender_queue_is_served(self):
        quick = self.ticket("M", self.quick, seconds=15)
        filtered = self.ticket("M", self.girls, seconds=10)
        girl1 = self.ticket("F", self.quick, seconds=2)
        girl2 = self.ticket("F", self.quick)
        services._match_once()
        self.matched_together(filtered, girl1)
        self.matched_together(quick, girl2)
        self.assertNotEqual(girl1.conversation_id, girl2.conversation_id)

    def test_gender_request_in_group_mode_does_not_take_two_player_arrival(self):
        group = MatchMode.objects.create(key="group-girls", title="گروهی", target_gender="F", size_min=3, size_max=4)
        filtered = self.ticket("M", group)
        quick = self.ticket("M", self.quick, seconds=5)
        girl = self.ticket("F", self.quick)
        services._match_once()
        self.matched_together(quick, girl)
        filtered.refresh_from_db()
        self.assertEqual(filtered.state, "QUEUED")
