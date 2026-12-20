from safety_fakes import stub_reviews
"""Replay cancellation, quota and snapshot boundaries without AI or Twitch access."""

from dataclasses import asdict, replace
from concurrent.futures import ThreadPoolExecutor
import io
import json
import tempfile
from pathlib import Path
from threading import Event
import unittest
from unittest.mock import patch

import autonomous as auto
from participation import Plan
from test_autonomous import FakeExecutor, line


def response(value):
    return io.BytesIO(json.dumps({"choices": [{"message": {"content": json.dumps(value)}}]}).encode())


class PipelineControllerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        stub_reviews(self)
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.now, self.monotonic = 10000., 5000.
        self.settings = replace(auto.AutoSettings(), enabled=True, pause_seconds=0,
                                check_min_seconds=0, check_max_seconds=0)
        auto.save_settings(self.root / "autonomous.json", self.settings)
        self.cfg = {"TWITCH_CHANNEL": "channel", "TWITCH_BOT_NAME": "helper",
                    "AI_MODEL": "exact/primary", "AI_FALLBACK_MODELS": "never",
                    "AI_PROMPT": "Характер", "AI_API_KEY": "test-secret",
                    "AI_CHAT_URL": "https://example.test/v1/chat/completions"}
        self.events = []
        self.controller = auto.Autonomous(self.cfg, self.root, clock=lambda: self.now,
            monotonic_clock=lambda: self.monotonic, choose_delay=lambda low, high: low, emit=self.events.append)
        self.executor = FakeExecutor()
        self.controller.executor = self.executor
        self.controller.connect(None, lambda: False)

    def tearDown(self):
        self.controller.close()
        self.temporary.cleanup()

    async def start(self):
        for index in range(3):
            self.controller.receive(line(f"viewer{index}", f"Победа над боссом {index}", f"id=msg{index};user-id={index+1}"))
        self.now += 3
        self.monotonic += 3
        await self.controller.tick()
        self.assertIsNotNone(self.controller.pending)

    def execute(self, *, plan=None, after_selection=None, generation_failure=None):
        pending = self.controller.pending
        basis = pending.messages[-1]["sequence"]
        plan = plan or Plan("reply", (basis,), (basis,), "viewer2", "reaction", "Поздравить с победой")
        calls = []
        def http(request, timeout):
            calls.append((json.loads(request.data), timeout))
            if len(calls) == 1:
                if after_selection:
                    after_selection()
                return response(asdict(plan))
            if generation_failure:
                raise generation_failure
            return response({"text": "Поздравляю с победой!"})
        function, *args = self.executor.calls[-1]
        with patch("ai_client.urllib.request.urlopen", side_effect=http):
            try:
                result = function(*args, **self.executor.kwargs[-1])
            except Exception as exc:
                pending.future.set_exception(exc)
            else:
                pending.future.set_result(result)
        return calls

    async def test_reply_uses_two_counted_calls_and_silent_uses_one(self):
        await self.start()
        calls = self.execute()
        await self.controller.tick()
        self.assertEqual(len(calls), 2)
        self.assertEqual([entry[0]["model"] for entry in calls], ["exact/primary"] * 2)
        self.assertEqual(len(self.controller.requests), 2)
        self.assertEqual(self.events[-1]["status"], "preview")
        persisted = json.loads((self.root / "autonomous-quota.json").read_text(encoding="utf-8"))
        self.assertEqual(len(persisted["requests"]), 2)
        self.assertEqual(len(persisted["times"]), 1)
        self.assertIn(3, self.controller.consumed_ids)
        self.controller.receive(line("another", "Ещё новый вопрос"))
        self.now += 3
        await self.controller.tick()
        calls = self.execute(plan=Plan("silent"))
        await self.controller.tick()
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(self.controller.requests), 3)

    async def test_fresh_message_survives_silence_streak(self):
        from message_history import MessageHistory
        self.controller.history_store = MessageHistory(self.root)
        auto.save_settings(self.root / 'autonomous.json', replace(self.settings, check_min_seconds=12, check_max_seconds=20))
        self.controller.refresh()
        self.controller.choose_delay = lambda low, high: high
        self.controller.consecutive_silents = 3
        await self.start()
        self.execute(plan=Plan('silent', reason='streamer_request'))
        await self.controller.tick()
        event = self.controller.history_store.safety_recent()[0]
        self.assertIn('selector_streamer_request', event['reasons'])
        self.assertEqual(event['context_metadata']['candidates'], 3)
        self.assertEqual(event['http_attempts'], (1, 0, 0))
        self.assertEqual(self.controller.next_check, self.now + 21)
        self.now += 1
        self.controller.receive(line('another', 'Наконец выпал редкий меч!'))
        self.now += 20
        await self.controller.tick()
        self.assertEqual(self.controller.pending.new_ids, {4})

    async def test_reward_between_stages_closes_opportunity_and_skips_second_call(self):
        await self.start()
        calls = self.execute(after_selection=self.controller.interrupt)
        await self.controller.tick()
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(self.controller.requests), 1)
        self.assertEqual(set(self.controller.consumed_ids), {1, 2, 3})
        self.assertFalse(self.controller.quota)

    async def test_settings_change_without_refresh_blocks_generation(self):
        await self.start()
        def edit():
            auto.save_settings(self.root / "autonomous.json", replace(self.settings, autonomous_prompt="Новый текст"))
        calls = self.execute(after_selection=edit)
        await self.controller.tick()
        self.assertEqual(len(calls), 1)
        self.assertFalse(self.controller.quota)

    async def test_close_between_stages_never_starts_generator(self):
        await self.start()
        calls = self.execute(after_selection=self.controller.close)
        self.assertEqual(len(calls), 1)
        self.assertFalse(self.controller.quota)

    async def test_cancel_before_first_http_does_not_spend_quota(self):
        await self.start()
        self.controller.interrupt()
        calls = self.execute()
        await self.controller.tick()
        self.assertFalse(calls)
        self.assertFalse(self.controller.requests)

    async def test_one_remaining_call_allows_selection_but_no_generation(self):
        auto.save_settings(self.root / "autonomous.json", replace(self.settings, request_hourly_limit=1))
        self.controller.refresh()
        await self.start()
        calls = self.execute()
        await self.controller.tick()
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(self.controller.requests), 1)
        self.assertFalse(self.controller.quota)
        self.assertEqual(self.events[-1]["status"], "skipped")
        self.assertLess(self.controller.next_check, self.now + 120)

    async def test_silent_is_possible_with_one_remaining_call(self):
        auto.save_settings(self.root / "autonomous.json", replace(self.settings, request_hourly_limit=1))
        self.controller.refresh()
        await self.start()
        calls = self.execute(plan=Plan("silent"))
        await self.controller.tick()
        self.assertEqual(len(calls), 1)
        self.assertEqual(self.events[-1]["status"], "silent")

    async def test_failure_of_generator_is_still_counted_and_no_private_error_is_logged(self):
        await self.start()
        calls = self.execute(generation_failure=TimeoutError("test-secret private body"))
        await self.controller.tick()
        self.assertEqual(len(calls), 2)
        self.assertEqual(len(self.controller.requests), 2)
        self.assertFalse(self.controller.quota)
        self.assertEqual(self.events[-1]["status"], "error")
        self.assertEqual(self.events[-1]["reason"], "autonomous_generation_timeout")
        self.assertNotIn("private body", str(self.events))
        self.assertNotIn("test-secret", str(self.events))
        self.assertEqual(self.controller.next_check, self.now + 120)

    async def test_short_ttl_timeout_delays_only_after_repetition(self):
        from message_history import MessageHistory
        store = self.controller.history_store = MessageHistory(self.root)
        await self.start()
        def elapsed():
            self.now += 19
            self.monotonic += 19
        for attempt in range(2):
            if attempt:
                self.controller.receive(line("newviewer", "Ещё одна победа в Доте!"))
                self.now += 3
                self.monotonic += 3
                await self.controller.tick()
            basis = self.controller.pending.messages[-1]
            selected = Plan("reply", (basis["sequence"],), (basis["sequence"],), basis["author"], "reaction", "Поздравить")
            calls = self.execute(plan=selected, after_selection=elapsed, generation_failure=TimeoutError("private"))
            self.assertEqual(calls[-1][1], 8)
            await self.controller.tick()
            event = store.safety_recent()[0]
            self.assertIn("timeout_ttl_budget", event["reasons"])
            self.assertEqual(event["context_metadata"]["ttl_left_ms"], 8000)
            self.assertEqual(event["context_metadata"]["http_timeout_ms"], 8000)
            self.assertEqual(event["http_attempts"], (1, 1, 0))
            self.assertEqual(self.controller.next_check >= self.now + 120, bool(attempt))

    async def test_old_generation_error_is_logged_without_changing_new_schedule(self):
        from message_history import MessageHistory
        store = self.controller.history_store = MessageHistory(self.root)
        await self.start()
        self.execute(generation_failure=TimeoutError("private"))
        self.controller.interrupt()
        self.controller.next_check = self.now + 7
        await self.controller.tick()
        self.assertEqual(self.controller.next_check, self.now + 7)
        self.assertEqual(store.page()["rows"][0]["reason"], "autonomous_generation_timeout")
        self.assertEqual(store.safety_recent()[0]["http_attempts"], (1, 1, 0))

    async def test_moderation_starts_a_fresh_short_timeout_streak(self):
        await self.start()
        first = self.controller.pending
        first.request_trace.diagnostics.append("timeout_ttl_budget")
        first.future.set_exception(auto.ParticipationError("autonomous_selection_timeout"))
        await self.controller.tick()
        self.controller.receive(":tmi.twitch.tv CLEARCHAT #channel")
        for index in range(3):
            self.controller.receive(line(f"new{index}", f"Матч окончен {index}"))
        self.now += 3
        await self.controller.tick()
        second = self.controller.pending
        self.assertNotEqual(first.generation, second.generation)
        second.request_trace.diagnostics.append("timeout_ttl_budget")
        second.future.set_exception(auto.ParticipationError("autonomous_selection_timeout"))
        await self.controller.tick()
        self.assertLess(self.controller.next_check, self.now + 120)

    async def test_selector_floor_skips_five_seconds_without_reserving_http(self):
        from message_history import MessageHistory
        store = self.controller.history_store = MessageHistory(self.root)
        auto.save_settings(self.root / 'autonomous.json', replace(self.settings, reply_ttl_seconds=15))
        self.controller.refresh()
        for index in range(3):
            self.controller.receive(line(f'viewer{index}', f'История победы {index}'))
        self.now += 10
        self.monotonic += 10
        await self.controller.tick()
        self.assertFalse(self.executor.calls)
        self.assertFalse(self.controller.requests)
        event = store.safety_recent()[0]
        self.assertIn('ttl_expired', event['reasons'])
        self.assertEqual(event['context_metadata']['basis_age_ms'], 10000)
        self.assertEqual(event['context_metadata']['ttl_skips'], 3)

    async def test_fresh_ack_cannot_extend_the_last_selector_candidate(self):
        from message_history import MessageHistory
        store = self.controller.history_store = MessageHistory(self.root)
        for index in range(3):
            self.controller.receive(line(f'viewer{index}', f'История победы {index}'))
        self.now += 22
        self.monotonic += 22
        self.controller.receive(line('other', 'ага'))
        self.now += 3
        self.monotonic += 3
        await self.controller.tick()
        self.assertEqual(self.execute(), [])
        await self.controller.tick()
        self.assertFalse(self.controller.requests)
        event = store.safety_recent()[0]
        self.assertIn('ttl_expired', event['reasons'])
        self.assertEqual(event['context_metadata']['basis_age_ms'], 25000)

    async def test_parent_deletion_after_selection_cancels_before_generation(self):
        self.controller.receive(line('other', 'Выбираю подарок', 'id=root;user-id=42'))
        self.controller.receive(line('neighbor', 'Другая тема', 'id=side;user-id=1'))
        self.controller.receive(line('viewer', 'Давай куплю', 'id=reply;user-id=2;reply-parent-msg-id=root'))
        self.now += 3
        self.monotonic += 3
        await self.controller.tick()
        plan = Plan('reply', (3,), (3,), 'viewer', 'reaction', 'поддержать', topic='подарок', version=2)
        def moderate():
            self.controller.receive('@target-msg-id=root :tmi.twitch.tv CLEARMSG #channel :deleted')
        self.assertEqual(len(self.execute(plan=plan, after_selection=moderate)), 1)
        await self.controller.tick()
        self.assertFalse(self.controller.quota)
        self.assertFalse(any(event['status'] in {'preview', 'published'} for event in self.events))

    async def test_generator_floor_stops_969ms_call_after_selection(self):
        from message_history import MessageHistory
        store = self.controller.history_store = MessageHistory(self.root)
        await self.start()
        def delayed():
            self.monotonic += 26.031
            self.now += 26.031
        calls = self.execute(after_selection=delayed)
        await self.controller.tick()
        event = store.safety_recent()[0]
        self.assertEqual(len(calls), 1)
        self.assertIn('ttl_expired', event['reasons'])
        self.assertEqual(event['stage'], 'generator_request')
        self.assertEqual(event['http_attempts'], (1, 0, 0))
        self.assertEqual(len(self.controller.requests), 1)

    async def test_generator_floor_rolls_back_slow_quota_write(self):
        await self.start()
        write = self.controller.write_quota
        def delayed(*args):
            write(*args)
            if len(args[1]) == 2:
                self.monotonic += 26
        with patch.object(self.controller, 'write_quota', side_effect=delayed):
            calls = self.execute()
        await self.controller.tick()
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(self.controller.requests), 1)
        self.assertEqual(len(json.loads((self.root / 'autonomous-quota.json').read_text())['requests']), 1)

    async def test_floor_does_not_limit_small_ttls_or_later_stages(self):
        auto.save_settings(self.root / 'autonomous.json', replace(self.settings, reply_ttl_seconds=5))
        self.controller.refresh()
        await self.start()
        calls = self.execute()
        self.assertEqual([timeout for _, timeout in calls], [2, 2])

    async def test_stale_after_generation_preserves_code_and_basis_age(self):
        from message_history import MessageHistory
        store = self.controller.history_store = MessageHistory(self.root)
        await self.start()
        self.assertEqual(len(self.execute()), 2)
        self.now += 4
        self.monotonic += 4
        for index in range(3):
            self.controller.receive(line(f'other{index}', f'Куплю пиццу {index}'))
        await self.controller.tick()
        event = store.safety_recent()[0]
        self.assertIn('stale_context', event['reasons'])
        self.assertEqual(event['context_metadata']['basis_age_ms'], 7000)
        self.assertEqual(event['http_attempts'], (1, 1, 0))

    async def test_shared_deadline_reduces_second_timeout(self):
        await self.start()
        def elapsed():
            self.now += 19
            self.monotonic += 19
        calls = self.execute(after_selection=elapsed)
        await self.controller.tick()
        self.assertEqual(calls[0][1], 20)
        self.assertEqual(calls[1][1], 8)
        self.assertEqual(self.events[-1]["status"], "preview")

    async def test_expired_deadline_and_wall_clock_rollback_both_stop_second_call(self):
        await self.start()
        def elapsed():
            self.monotonic += 31
            self.now -= 100
        calls = self.execute(after_selection=elapsed)
        await self.controller.tick()
        self.assertEqual(len(calls), 1)
        self.assertFalse(self.controller.quota)

    async def test_selected_older_anchor_tightens_generator_and_publication_deadline(self):
        self.controller.receive(line("old", "Победил босса"))
        self.now += 15
        self.monotonic += 15
        await self.start()
        calls = self.execute(plan=Plan("reply", (1,), (1,), "old", "reaction", "Поздравить"))
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[1][1], 12)
        # Newer rows in the batch and a rollback cannot revive the old anchor.
        self.monotonic += 13
        self.now -= 100
        await self.controller.tick()
        self.assertFalse(self.controller.quota)

    async def test_selected_anchor_can_expire_during_selection_despite_newer_rows(self):
        self.controller.receive(line("old", "Победил босса"))
        self.now += 15
        self.monotonic += 15
        await self.start()
        def elapsed():
            self.monotonic += 13
            self.now -= 100
        calls = self.execute(plan=Plan("reply", (1,), (1,), "old", "reaction", "Поздравить"), after_selection=elapsed)
        self.assertEqual(len(calls), 1)
        self.assertFalse(self.controller.quota)

    async def test_slow_quota_write_does_not_launch_http_after_deadline(self):
        await self.start()
        write = self.controller.write_quota
        def slow_write(*args):
            write(*args)
            self.now += 31
            self.monotonic += 31
        with patch.object(self.controller, "write_quota", side_effect=slow_write):
            calls = self.execute()
        await self.controller.tick()
        self.assertFalse(calls)
        self.assertFalse(self.controller.quota)
        self.assertEqual(len(self.controller.requests), 0)  # No HTTP started; rollback precedes HTTP under the lock.
        self.assertEqual(json.loads((self.root / 'autonomous-quota.json').read_text())['requests'], [])

    async def test_selector_floor_after_slow_quota_write_refunds_before_http(self):
        await self.start()
        write = self.controller.write_quota
        def delayed(*args):
            write(*args)
            if args[1]:
                self.monotonic += 22
                self.now += 22
        with patch.object(self.controller, 'write_quota', side_effect=delayed):
            self.assertFalse(self.execute())
        await self.controller.tick()
        self.assertFalse(self.controller.requests)
        self.assertEqual(json.loads((self.root / 'autonomous-quota.json').read_text())['requests'], [])

    async def test_counter_write_failure_blocks_http_and_fails_closed(self):
        await self.start()
        with patch.object(auto, "write_json", side_effect=OSError("private path")):
            calls = self.execute()
        await self.controller.tick()
        self.assertFalse(calls)
        self.assertTrue(self.controller.quota_error)
        self.assertNotIn("private path", str(self.events))
        self.assertEqual(self.events[-1]["status"], "error")
        self.assertIn("счётчик", self.events[-1]["reason"])

    async def test_http_and_publication_reservations_preserve_both_counters_across_threads(self):
        await self.start()
        entered, release = Event(), Event()
        write = self.controller.write_quota
        def delayed_write(quota, requests, text):
            if requests and not quota:
                entered.set()
                if not release.wait(2):
                    raise TimeoutError("test barrier")
            write(quota, requests, text)
        with patch.object(self.controller, "write_quota", side_effect=delayed_write), ThreadPoolExecutor(max_workers=2) as workers:
            first = workers.submit(self.executor.kwargs[-1]["before_request"])
            try:
                self.assertTrue(entered.wait(1))
                second = workers.submit(self.controller.reserve, "Опубликованная реплика", (3,))
            finally:
                release.set()
            self.assertGreater(first.result(timeout=2), 0)
            second.result(timeout=2)
        persisted = json.loads((self.root / "autonomous-quota.json").read_text(encoding="utf-8"))
        self.assertEqual(len(persisted["requests"]), 1)
        self.assertEqual(len(persisted["times"]), 1)
        self.assertEqual(persisted["last_text"], "Опубликованная реплика")

    async def test_one_snapshot_includes_profile_and_memory_mutations(self):
        self.controller.profiles = [{"login": "viewer2", "user_id": "3", "enabled": True,
            "prompt": "Первоначальная личная инструкция", "aliases": []}]
        self.controller.memory_data = {"streamer": {"facts": ["Играем в хоррор"], "jokes": [], "avoid": []},
            "viewers": [{"login": "viewer2", "user_id": "3", "facts": ["Первоначальный факт"], "jokes": [], "avoid": []}]}
        await self.start()
        def mutate():
            self.controller.profiles[0]["prompt"] = "Изменённая инструкция"
            self.controller.memory_data["viewers"][0]["facts"][0] = "Изменённый факт"
            self.controller.cfg["AI_PROMPT"] = "Изменённый характер"
        calls = self.execute(after_selection=mutate)
        payload = str(calls[1][0]["messages"])
        self.assertIn("Первоначальная личная инструкция", payload)
        self.assertIn("Первоначальный факт", payload)
        self.assertNotIn("Изменённ", payload)

    async def test_already_used_basis_cannot_be_reanswered_with_new_wording(self):
        await self.start()
        self.execute()
        await self.controller.tick()
        self.controller.receive(line("other", "Продолжение разговора"))
        self.now += 3
        await self.controller.tick()
        calls = self.execute(plan=Plan("reply", (3, 4), (3, 4), "viewer2", "reaction", "Ещё раз поздравить"))
        await self.controller.tick()
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(self.controller.quota), 1)
        self.assertEqual(self.events[-1]["status"], "skipped")


class IRCMetadataTests(unittest.TestCase):
    def test_reply_links_ids_mentions_and_author_identity_survive_buffering(self):
        buffer = auto.ChatBuffer()
        tags = "id=reply1;user-id=123;reply-parent-msg-id=parent1;reply-parent-user-id=456;reply-parent-user-login=Other;reply-thread-parent-msg-id=root1"
        self.assertTrue(buffer.add_irc(line("viewer", "@Other согласен, @OTHER!", tags), "channel", "helper", 10, auto.AutoSettings()))
        row = buffer.messages[-1]
        self.assertEqual(row["message_id"], "reply1")
        self.assertEqual(row["reply_parent_id"], "parent1")
        self.assertEqual(row["reply_parent_user_id"], "456")
        self.assertEqual(row["reply_parent_login"], "other")
        self.assertEqual(row["thread_id"], "root1")
        self.assertEqual(row["mentions"], ("other",))
        self.assertEqual(row["user_id"], "123")

