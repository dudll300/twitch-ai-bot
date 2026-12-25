"""Autonomous mode invariants: preview isolation, paid priority, quotas, TTL, Plan v2 schema and scene guards."""

import asyncio
from concurrent.futures import Future
from dataclasses import asdict, replace
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch

import autonomous as auto
from conversation_roles import SourceRole
from conversation_scene import SceneLink, build_scene, is_substantive_answer, reconcile_plan
from message_history import MessageHistory
import participation as part
from safety import SafetyReview
from safety_fakes import stub_reviews


CFG = dict(
    TWITCH_CHANNEL="room",
    TWITCH_BOT_NAME="helper",
    AI_MODEL="primary",
    AI_API_KEY="fixture-secret-key",
    AI_CHAT_URL="https://example.invalid/v1/chat/completions",
    AI_PROMPT="Ты Чунда — собеседница Twitch-чата.",
)


def _json_resp(value):
    return io.BytesIO(json.dumps({"choices": [{"message": {"content": json.dumps(value, ensure_ascii=False)}}]}).encode("utf-8"))


def _msg(seq, text, author="alice", *, t=100.0, user_id="1", **extra):
    return dict(sequence=seq, text=text, author=author, time=t + seq, user_id=user_id,
                message_id=extra.pop("message_id", f"m-{seq}"),
                reply_parent_id=extra.pop("reply_parent_id", ""),
                reply_parent_user_id=extra.pop("reply_parent_user_id", ""),
                reply_parent_login=extra.pop("reply_parent_login", ""),
                thread_id=extra.pop("thread_id", ""),
                mentions=extra.pop("mentions", ()), **extra)


class FakeExecutor:
    def __init__(self):
        self.futures = []
        self.calls = []
        self.kwargs = []

    def submit(self, fn, *args, **kwargs):
        fut = Future()
        self.futures.append(fut)
        self.calls.append((fn, *args))
        self.kwargs.append(kwargs)
        return fut

    def shutdown(self, **kwargs):
        pass


class AutonomousControllerInvariantTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        stub_reviews(self)
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.now = 10000.0
        self.paid_busy = False
        self.sent = []
        self.events = []
        self.settings = replace(
            auto.AutoSettings(), enabled=True, mode="publish",
            min_messages=2, min_authors=2, pause_seconds=30,
            check_min_seconds=0, check_max_seconds=0, settle_seconds=0, max_wait_seconds=0,
        )
        auto.save_settings(self.root / "autonomous.json", self.settings)
        self._start_controller()

    def tearDown(self):
        self.controller.close()
        self.tmp.cleanup()

    def _start_controller(self):
        if hasattr(self, "controller"):
            self.controller.close()
        self.executor = FakeExecutor()
        self.history = MessageHistory(self.root, clock=lambda: self.now)
        self.controller = auto.Autonomous(
            dict(CFG), self.root, clock=lambda: self.now, monotonic_clock=lambda: self.now,
            choose_delay=lambda a, b: a, emit=self.events.append, history_store=self.history,
        )
        self.controller.executor = self.executor

        async def fake_send(text, valid, reserve, **kwargs):
            if not valid():
                return False
            reserve()
            self.sent.append(text)
            return True

        self.controller.connect(fake_send, lambda: self.paid_busy)

    def _chat(self, prefix="Босс"):
        self.controller.receive(f"@id=a{int(self.now)};user-id=1 :alice!a@b PRIVMSG #room :{prefix} сложный сегодня")
        self.controller.receive(f"@id=b{int(self.now)};user-id=2 :bob!a@b PRIVMSG #room :Да, {prefix} жесткий")

    async def test_disabled_zero_limit_and_paid_priority_block_autonomous_ai(self):
        auto.save_settings(self.root / "autonomous.json", replace(self.settings, enabled=False))
        self.controller.refresh()
        self._chat()
        await self.controller.tick()
        self.assertEqual(len(self.executor.futures), 0)

        auto.save_settings(self.root / "autonomous.json", replace(self.settings, enabled=True, hourly_limit=0))
        self.controller.refresh()
        self._chat("Лимит")
        await self.controller.tick()
        self.assertEqual(len(self.executor.futures), 0)

        # Paid reward priority blocks start AND discards in-flight autonomous reply.
        auto.save_settings(self.root / "autonomous.json", self.settings)
        self.controller.refresh()
        self._chat("Награда")
        self.paid_busy = True
        await self.controller.tick()
        self.assertEqual(len(self.executor.futures), 0)
        self.paid_busy = False
        await self.controller.tick()
        self.assertEqual(len(self.executor.futures), 1)
        self.controller.interrupt()
        self.executor.futures[-1].set_result(part.Decision("reply", "Ответ", "bob", (2,), "reaction"))
        await self.controller.tick()
        self.assertEqual(self.sent, [])

    async def test_preview_never_publishes_even_after_live_switch_to_publish(self):
        auto.save_settings(self.root / "autonomous.json", replace(self.settings, mode="preview"))
        self.controller.refresh()
        self._chat("Превью")
        await self.controller.tick()
        self.assertEqual(len(self.executor.futures), 1)
        # Switch live to publish while preview result is in flight: must NOT publish it!
        auto.save_settings(self.root / "autonomous.json", replace(self.settings, mode="publish"))
        self.controller.refresh()
        self.executor.futures[-1].set_result(part.Decision("reply", "Подготовлено в превью", "bob", (2,), "reaction"))
        await self.controller.tick()
        self.assertEqual(self.sent, [])

    async def test_ttl_expiry_and_unwritable_quota_fail_closed(self):
        self._chat("Протух")
        await self.controller.tick()
        self.now += self.settings.reply_ttl_seconds + 1
        self.executor.futures[-1].set_result(part.Decision("reply", "Поздний ответ", "bob", (2,), "reaction"))
        await self.controller.tick()
        self.assertEqual(self.sent, [])

        # Unwritable quota file blocks HTTP calls completely.
        with patch.object(auto, "write_json", side_effect=OSError("disk readonly")):
            with self.assertRaises(part.RequestCancelled):
                self.controller.before_request(
                    self.controller.generation, auto.Event(),
                    auto.RequestWindow(self.now + 20, self.now + 20),
                )
        self.assertTrue(self.controller.quota_error)

    async def test_channel_quota_persists_across_restart_and_parallel_instances(self):
        with tempfile.TemporaryDirectory() as td:
            def make(channel, t):
                c = auto.Autonomous(dict(CFG, TWITCH_CHANNEL=channel), Path(td), emit=lambda _: None, clock=lambda: t)
                self.addCleanup(c.close)
                return c

            a, b = make("room", 100), make("room", 101)
            a.reserve("first")
            b.reserve("second")
            other = make("other", 102)
            self.assertFalse(other.quota)
            other.reserve("other message")
            self.assertEqual(make("room", 105).quota, [100, 101])
            self.assertFalse(make("room", 5000).last_text)

    async def test_full_cycle_quota_gate_skips_doomed_selector_with_two_slots_left(self):
        auto.save_settings(self.root / "autonomous.json", replace(self.settings, request_hourly_limit=40))
        self.controller.refresh()
        self._chat("Квота")
        self.controller.requests = [self.now - 10.0] * 38
        self.assertEqual(self.controller.wait_reason(), "quota_exhausted")
        self.assertFalse(self.controller.eligible())
        # When 1 slot expires within reply_ttl_seconds, 3 slots are available -> ready.
        self.controller.requests = [self.now - 3590.0] + [self.now - 10.0] * 37
        self.assertEqual(self.controller.wait_reason(), "ready")

    async def test_one_time_praise_followup_bypasses_pause_once_without_looping(self):
        auto.save_settings(self.root / "autonomous.json", replace(
            self.settings, pause_seconds=180, check_min_seconds=12, check_max_seconds=20,
        ))
        self.controller.refresh()
        self.controller.quota = [self.now]
        self.controller.next_check = self.now + 15.0
        self.controller.remember_reply("@alice Отличный билд.", target="alice", basis=(1,))
        self.now += 10.0
        self.controller.receive("@id=p1;user-id=1 :bob!u@h PRIVMSG #room :Обычная реплика")
        self.assertEqual(self.controller.wait_reason(), "pause")
        self.controller.receive("@id=p2;user-id=2 :alice!u@h PRIVMSG #room :Спасибо ботик")
        self.assertEqual(self.controller.wait_reason(), "ready")
        await self.controller.tick()
        self.executor.futures[-1].set_result(part.Decision("reply", "Рада помочь!", "alice", (2,), "reaction"))
        await self.controller.tick()
        self.assertEqual(len(self.sent), 1)
        # Second praise right after must NOT bypass pause again.
        self.now += 5.0
        self.controller.receive("@id=p3;user-id=3 :carol!u@h PRIVMSG #room :Молодец ботик!")
        self.assertEqual(self.controller.wait_reason(), "pause")

    async def test_greeting_budget_persists_across_restart_without_blocking_content(self):
        auto.save_settings(self.root / "autonomous.json", replace(
            self.settings, min_messages=1, min_authors=1, pause_seconds=0,
        ))
        self._start_controller()

        async def run_batch(text):
            self.controller.receive(f"@id=g{int(self.now)};user-id=1 :alice!a@b PRIVMSG #room :{text}")
            self.controller.next_check = self.now
            await self.controller.tick()
            pending = self.controller.pending
            self.assertIsNotNone(pending)
            fn, *args = self.executor.calls[-1]
            calls = []

            def fake_http(req, timeout):
                calls.append(json.loads(req.data))
                return _json_resp({"version": 2, "action": "silent", "reason": "no_reason"})

            with patch("ai_client.urllib.request.urlopen", side_effect=fake_http):
                res = fn(*args, **self.executor.kwargs[-1])
            pending.future.set_result(res)
            await self.controller.tick()
            return calls

        self.assertEqual(len(await run_batch("ку")), 1)
        self._start_controller()
        self.now += 5
        # Still inside 600s greeting cooldown -> 0 HTTP calls.
        self.assertEqual(await run_batch("привет"), [])
        # Real content still triggers selector immediately.
        self.now += 5
        self.assertEqual(len(await run_batch("Почему щит не сработал?")), 1)


class ChatBufferPlanSchemaAndSceneTests(unittest.TestCase):
    def test_chat_buffer_filters_spam_rewards_and_counts_distinct_coauthors(self):
        buf = auto.ChatBuffer()
        s = auto.AutoSettings()
        for bad in (
            ":helper!u@h PRIVMSG #room :self",
            ":alice!u@h PRIVMSG #room :!cmd",
            ":alice!u@h PRIVMSG #room :aaaaaaaaaa",
            "@custom-reward-id=123 :alice!u@h PRIVMSG #room :paid question",
        ):
            self.assertFalse(buf.add_irc(bad, "room", "helper", 10, s))
        self.assertTrue(buf.add_irc("@id=1;user-id=1 :alice!u@h PRIVMSG #room :Куда идти?", "room", "helper", 10, s))
        self.assertFalse(buf.add_irc("@id=2;user-id=2 :bob!u@h PRIVMSG #room :Куда идти?", "room", "helper", 11, s))
        self.assertEqual(len(buf.messages), 1)
        self.assertEqual(buf.unique_authors(buf.messages), {"alice", "bob"})

    def test_plan_v2_rejects_mixed_threads_invented_ids_and_disconnected_chains(self):
        rows = [
            _msg(1, "Первая ветка", "alice", message_id="m1", thread_id="t1"),
            _msg(2, "Вторая ветка", "bob", message_id="m2", thread_id="t2"),
        ]
        # Mixing threads must fail.
        mixed = part.Plan("reply", (1, 2), (2,), "bob", "reaction", "реакция", topic="разное", version=2,
                          links=(SceneLink(1, 2, "continuation", "Вторая ветка"),))
        with self.assertRaises(Exception):
            part.check_plan(mixed, rows, {2})
        # Invented ID must fail.
        unknown = part.Plan("reply", (1, 99), (2,), "bob", "reaction", "реакция", topic="разное", version=2)
        with self.assertRaises(Exception):
            part.check_plan(unknown, rows, {2})
        # Disconnected messages without links must fail.
        rows2 = [_msg(1, "Играем в игру", "alice"), _msg(2, "Посадки много весят", "bob")]
        disconnected = part.Plan("reply", (1, 2), (2,), "bob", "reaction", "реакция", topic="посадки", version=2)
        with self.assertRaises(part.PlanSchemaError):
            part.check_plan(disconnected, rows2, {2})
        # Silent plan spends only 1 HTTP call (selector only).
        with patch("ai_client.urllib.request.urlopen", return_value=_json_resp({"version": 2, "action": "silent", "reason": "no_reason"})) as opener:
            dec = part.request_decision(CFG, rows2, auto.AutoSettings(), new_ids={2})
        self.assertEqual(dec.action, "silent")
        self.assertEqual(opener.call_count, 1)

    def test_scene_guards_nonanswers_and_personal_questions_for_streamer(self):
        q = dict(author="alice", time=100, text="Какой сегодня уровень?", message_id="m")
        for non_ans in ("Я тоже жду", "жиза", "плюсую", "кто бы знал", "подожду"):
            self.assertFalse(is_substantive_answer(q, dict(author="bob", time=101, text=non_ans, reply_parent_id="m")))
        self.assertTrue(is_substantive_answer(q, dict(author="bob", time=101, text="12 уровень", reply_parent_id="m")))

        # Personal question with unknown recipient must stay observer, not answer for streamer.
        rows = [_msg(1, "Слушала такое в 16?", "alice")]
        plan = part.Plan("reply", (1,), (1,), "alice", "answer", "ответить про музыку",
                         source_roles=(SourceRole(1, "unknown"),), topic="музыка", version=2)
        reconciled = reconcile_plan(plan, build_scene(rows, plan.source_roles), rows)
        self.assertEqual(reconciled.stance, "observer")

    def test_uncertain_answer_link_downgrades_to_continuation_and_generator_uses_25s_timeout(self):
        rows = [
            _msg(1, "Сегодня вообще тяжёлый босс выпал", "alice"),
            _msg(2, "Да там билд через щит решает", "bob"),
        ]
        selector_plan = {
            "version": 2, "action": "reply", "conversation": [1, 2], "basis": [2],
            "target": "bob", "reason": "reaction", "topic": "билд через щит",
            "intent": "поддержать совет",
            "links": [{"source": 1, "target": 2, "kind": "answer", "evidence": "билд через щит решает"}],
        }
        timeouts = []
        observed_context = {}

        def fake_urlopen(req, timeout):
            timeouts.append(timeout)
            if len(timeouts) == 1:
                return _json_resp(selector_plan)
            return _json_resp({"text": "Через щит реально спокойнее переживать фазу."})

        trace = part.RequestTrace()
        with patch("ai_client.urllib.request.urlopen", side_effect=fake_urlopen):
            decision = part.request_decision(
                CFG, rows, auto.AutoSettings(), new_ids={2}, request_trace=trace,
                on_result=lambda d, ctx: observed_context.update(ctx or {}),
            )
        self.assertEqual(decision.action, "reply")
        self.assertIn("link_answer_downgraded", trace.diagnostics)
        self.assertEqual(timeouts, [20, 25])
        self.assertEqual(observed_context["conversation_scene"]["links"][0]["kind"], "continuation")
        self.assertNotIn("question_state", observed_context["conversation_scene"]["messages"][0])


if __name__ == "__main__":
    unittest.main()
