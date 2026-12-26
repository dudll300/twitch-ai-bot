"""Moderation (CLEARMSG / CLEARCHAT) invariants across ChatBuffer, MessageHistory, rewards and autonomous mode."""

import asyncio
from concurrent.futures import Future
from dataclasses import asdict, replace
import io
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import AsyncMock, Mock, patch

import autonomous
import bot
import irc
from message_history import MessageHistory
from participation import Decision, Plan
from reward_worker import wait_for_rewards
from safety import SafetyReview
from safety_fakes import stub_reviews


CFG = dict(
    TWITCH_CHANNEL="room",
    TWITCH_CLIENT_ID="demo",
    TWITCH_BOT_NAME="helper",
    TWITCH_REWARD_TITLE="Ask",
    AI_BASE_URL="https://example.invalid/v1",
    AI_CHAT_URL="https://example.invalid/v1/chat/completions",
    AI_MODEL="primary",
    AI_API_KEY="fixture-only",
    AI_FALLBACK_MODELS="backup",
)


def _json_resp(value):
    return io.BytesIO(json.dumps({"choices": [{"message": {"content": json.dumps(value)}}]}).encode("utf-8"))


class ModerationParsingAndBufferTests(unittest.TestCase):
    def test_clearmsg_clearchat_tombstones_coauthors_and_malformed_tags(self):
        buf = autonomous.ChatBuffer()
        s = autonomous.AutoSettings()
        self.assertTrue(buf.add_irc("@id=m1;user-id=10 :alice!a@b PRIVMSG #room :Куда идти?", "room", "helper", 100, s))
        self.assertFalse(buf.add_irc("@id=m2;user-id=11 :bob!a@b PRIVMSG #room :Куда идти?", "room", "helper", 101, s))
        self.assertEqual(buf.unique_authors(buf.messages), {"alice", "bob"})

        # Deleting bob's duplicate message via CLEARMSG removes bob from unique_authors.
        ev_m2 = irc.moderation_event("@target-msg-id=m2 :tmi.twitch.tv CLEARMSG #room :Куда идти?", "room")
        buf.moderate(ev_m2, 102)
        self.assertEqual(buf.unique_authors(buf.messages), {"alice"})

        # Deleting m1 removes the message and tombstones replay of m1.
        ev_m1 = irc.moderation_event("@target-msg-id=m1 :tmi.twitch.tv CLEARMSG #room :Куда идти?", "room")
        buf.moderate(ev_m1, 103)
        self.assertEqual(len(buf.messages), 0)
        self.assertFalse(buf.add_irc("@id=m1;user-id=10 :alice!a@b PRIVMSG #room :Куда идти?", "room", "helper", 104, s))

        # Other channel and spoofed chat lines are ignored; malformed tag fails safe (uncertain).
        self.assertIsNone(irc.moderation_event("@target-msg-id=m9 :tmi.twitch.tv CLEARMSG #other :x", "room"))
        self.assertIsNone(irc.moderation_event(":alice!a@b PRIVMSG #room :CLEARCHAT #room :bob", "room"))
        malformed = irc.moderation_event("@target-msg-id=a;target-msg-id=b :tmi.twitch.tv CLEARMSG #room :x", "room")
        self.assertEqual(malformed.kind, "uncertain")

    def test_history_moderation_fences_immediately_and_persists_without_deleting_archive(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            h = MessageHistory(root, clock=lambda: 1000.0)
            rec = h.add(
                "autonomous", "sent", channel="room", viewer="alice", viewer_id="42",
                sent_text="@alice Привет",
                context={"basis": [1], "conversation": [dict(sequence=1, author="alice", user_id="42", message_id="src-1", text="hi")]},
            )
            self.assertEqual(len(h.recent_public_replies("room", 1010.0)), 1)
            # Immediate memory fence takes effect BEFORE flush_moderation writes to SQLite.
            h.note_moderation("room", irc.ModerationEvent("message", message_id="src-1"))
            self.assertEqual(h.recent_public_replies("room", 1010.0), [])
            # Failed storage flush keeps the fence active until flush succeeds.
            with patch.object(h, "_write", return_value=None):
                self.assertFalse(h.flush_moderation())
            self.assertEqual(h.recent_public_replies("room", 1010.0), [])
            # Successful flush persists invalidation across restart while keeping archive row.
            self.assertTrue(h.flush_moderation())
            reopened = MessageHistory(root, clock=lambda: 1010.0)
            self.assertEqual(reopened.recent_public_replies("room", 1010.0), [])
            self.assertIsNotNone(reopened.detail(rec))


class RewardModerationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.reader = asyncio.StreamReader()
        self.writer = Mock(drain=AsyncMock(), wait_closed=AsyncMock())
        self.listener = None
        self.release = threading.Event()
        self.addCleanup(self.release.set)

        async def receive(listener):
            self.listener = listener
            await asyncio.Event().wait()

        for obj, name, kw in (
            (bot, "ROOT", dict(new=self.root)),
            (bot, "get_access_token", dict(return_value="fake")),
            (bot, "fetch_channel_info", dict(return_value={})),
            (bot.asyncio, "open_connection", dict(new=AsyncMock(return_value=(self.reader, self.writer)))),
            (bot.RewardListener, "prepare", dict(new=AsyncMock())),
            (bot.RewardListener, "_token", dict(new=AsyncMock(return_value="fake"))),
            (bot.RewardListener, "run", dict(new=receive)),
        ):
            p = patch.object(obj, name, **kw)
            self.addCleanup(p.stop)
            p.start()
        ai_patch = patch.object(bot, "call_ai", return_value="answer")
        self.addCleanup(ai_patch.stop)
        self.ai = ai_patch.start()
        self.app = bot.Bot(CFG)
        self.queue = None
        self._worker_task = None
        orig_worker = self.app.worker

        async def tracked(w, q):
            self.queue = q
            self._worker_task = asyncio.current_task()
            await orig_worker(w, q)

        p = patch.object(self.app, "worker", tracked)
        self.addCleanup(p.stop)
        p.start()
        self.session = asyncio.create_task(self.app.connection())
        await self.until(lambda: self.listener is not None and self._worker_task is not None)
        await self.sync(":tmi.twitch.tv ROOMSTATE #room")

    async def asyncTearDown(self):
        self.release.set()
        self.reader.feed_eof()
        await asyncio.wait_for(self.session, 5)
        self.app.autonomous.close()

    async def until(self, pred):
        async def wait():
            while not pred():
                await asyncio.sleep(0.005)
        await asyncio.wait_for(wait(), 5)

    async def sync(self, line):
        token = str(len(self.writer.write.call_args_list))
        self.reader.feed_data(f"{line}\r\nPING :{token}\r\n".encode())
        await self.until(lambda: any(c.args[0] == f"PONG :{token}\r\n".encode()
                                     for c in self.writer.write.call_args_list))

    async def reward(self, rid="one"):
        self.app.last_sent = 0
        await self.listener.handle_notification({"event": dict(
            id=rid, user_login="alice", user_id="42", user_input="hello " + rid, reward={"title": "Ask"})})
        await wait_for_rewards(self.queue, self._worker_task)

    def statuses(self):
        return {r["redemption_id"]: r["status"] for r in self.app.history.page(kind="reward")["rows"]}

    async def test_ban_during_registration_and_login_only_clearchat_clear_ram(self):
        # Ban during queued intake cancels before AI runs.
        orig_add = self.app.history_add

        async def add_then_ban(status, **values):
            res = await orig_add(status, **values)
            if status == "queued":
                await self.sync("@target-user-id=42 :tmi.twitch.tv CLEARCHAT #room :alice")
            return res

        with patch.object(self.app, "history_add", add_then_ban):
            await self.reward("ban-intake")
        self.ai.assert_not_called()
        self.assertEqual(self.statuses()["ban-intake"], "cancelled")

        # Normal send populates RAM history under user_id "42"; login-only CLEARCHAT clears it.
        await self.reward("normal-send")
        self.assertIn("42", self.app.histories)
        await self.sync(":tmi.twitch.tv CLEARCHAT #room :alice")
        self.assertNotIn("42", self.app.histories)

    async def test_source_moderation_cancels_reward_while_unrelated_clearmsg_does_not(self):
        # Deleting anchor, non-anchor conversation message, or foreign author cancels in-flight reward.
        for rid, event in (
            ("c-anchor", "@target-msg-id=anchor :tmi.twitch.tv CLEARMSG #room :old"),
            ("c-extra", "@target-msg-id=extra :tmi.twitch.tv CLEARMSG #room :other"),
            ("c-foreign", ":tmi.twitch.tv CLEARCHAT #room :bob"),
        ):
            self.release.clear()
            started = threading.Event()
            self.app.history.add(
                "autonomous", "sent", channel="room", viewer="alice", viewer_id="42",
                sent_text="@alice previous",
                context={"basis": [1], "conversation": [
                    dict(sequence=1, author="alice", user_id="42", text="old", message_id="anchor"),
                    dict(sequence=2, author="bob", user_id="43", text="other", message_id="extra"),
                ]},
            )
            orig_pub = self.app.history.recent_public_replies

            def pause(*args, **kwargs):
                started.set()
                if not self.release.wait(5):
                    raise AssertionError("snapshot stalled")
                return orig_pub(*args, **kwargs)

            with patch.object(self.app.history, "recent_public_replies", pause):
                task = asyncio.create_task(self.reward(rid))
                await self.until(started.is_set)
                await self.sync(event)
                self.release.set()
                await task
            self.assertEqual(self.statuses()[rid], "cancelled")
            self.ai.assert_not_called()

        # Unrelated CLEARMSG during AI does NOT cancel reward.
        self.release.clear()
        ai_started = threading.Event()

        def slow_ai(*args, **kwargs):
            ai_started.set()
            assert self.release.wait(5)
            return "fresh answer"

        self.ai.side_effect = slow_ai
        task = asyncio.create_task(self.reward("unrelated-ok"))
        await self.until(ai_started.is_set)
        await self.sync("@target-msg-id=unrelated-id :tmi.twitch.tv CLEARMSG #room :nope")
        self.release.set()
        await task
        self.assertEqual(self.statuses()["unrelated-ok"], "sent")


class AutonomousModerationTests(unittest.IsolatedAsyncioTestCase):
    async def test_moderation_during_autonomous_generation_prevents_send_and_memory(self):
        stub_reviews(self)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            now = [100.0]
            autonomous.save_settings(root / "autonomous.json", replace(
                autonomous.AutoSettings(), enabled=True, mode="publish",
                min_messages=1, min_authors=1, pause_seconds=0,
                check_min_seconds=0, check_max_seconds=0, settle_seconds=0, max_wait_seconds=0,
            ))
            store = MessageHistory(root, clock=lambda: now[0])
            sent = []

            async def fake_send(text, valid, reserve, **kwargs):
                if not valid():
                    return False
                reserve()
                sent.append(text)
                return True

            class FakeExec:
                def __init__(self):
                    self.futures = []

                def submit(self, fn, *args, **kwargs):
                    fut = Future()
                    self.futures.append(fut)
                    return fut

                def shutdown(self, **kwargs):
                    pass

            ctrl = autonomous.Autonomous(CFG, root, clock=lambda: now[0], monotonic_clock=lambda: now[0],
                                         choose_delay=lambda a, b: a, emit=lambda _: None, history_store=store)
            ctrl.executor = FakeExec()
            ctrl.connect(fake_send, lambda: False)
            try:
                ctrl.receive("@id=m1;user-id=42 :alice!a@b PRIVMSG #room :Как пройти босса?")
                await ctrl.tick()
                self.assertIsNotNone(ctrl.pending)
                # Moderator deletes m1 before AI finishes.
                ctrl.receive("@target-msg-id=m1 :tmi.twitch.tv CLEARMSG #room :Как пройти босса?")
                ctrl.executor.futures[-1].set_result(Decision("reply", "Попробуй щит.", "alice", (1,), "answer"))
                await ctrl.tick()
                self.assertEqual(sent, [])
                self.assertEqual(list(ctrl.recent_replies), [])
                self.assertEqual(ctrl.quota, [])
            finally:
                ctrl.close()


if __name__ == "__main__":
    unittest.main()
