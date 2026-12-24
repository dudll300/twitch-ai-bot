"""Offline release checks. No real channel, credentials or provider requests."""
import asyncio
import http.client
import io
import json
from pathlib import Path
import socket
import sqlite3
import tempfile
import threading
import time
import unittest
from unittest.mock import AsyncMock, Mock, patch
import urllib.error

import ai_client
import autonomous
import bot
import rewards
import testing
import twitch_auth
from irc import ModerationEvent
from local_context_builder import parse_import_cards
from message_history import MessageHistory
from privacy import HIDDEN_DATA
from profiles import validate_profiles
from safety_settings import PolicyStore, policy_scope
from test_audit_fixes import CFG
import test_audit_publication as pipeline
from viewer_recognition import related_context


class TransportTests(unittest.TestCase):
    def test_limit_successful_json_without_content_length(self):
        body = b'{"data":[]}' + b' ' * (5 * 1024 * 1024)
        with self.assertRaises(twitch_auth.TemporaryTwitchError):
            twitch_auth._oauth_json(io.BytesIO(body))
        with patch("urllib.request.urlopen", return_value=io.BytesIO(body)), self.assertRaises(
                twitch_auth.TemporaryTwitchError):
            rewards.api_json("/channels", "fixture", "fixture")
        with patch("urllib.request.urlopen", return_value=io.BytesIO(body)), self.assertRaises(RuntimeError):
            testing.fetch_models(testing.Credentials("https://example.invalid", "fake"))

    def test_slow_body_and_error_have_a_real_wall_deadline(self):
        for status in (200, 503):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as d, \
                    policy_scope(PolicyStore(Path(d))), patch("urllib.request.urlopen") as opener:
                client, server = socket.socketpair()
                with client, server:
                    client.settimeout(0.2)
                    server.sendall(f"HTTP/1.1 {status} Test\r\nContent-Length: 30\r\n\r\n".encode())
                    response = http.client.HTTPResponse(client)
                    response.begin()
                    if status == 200:
                        opener.return_value = response
                    else:
                        opener.side_effect = urllib.error.HTTPError(CFG['AI_CHAT_URL'], status, 'error', {}, response)
                    stop = threading.Event()

                    def drip():
                        for _ in range(30):
                            if stop.wait(.03):
                                return
                            try:
                                server.sendall(b" ")
                            except OSError:
                                return

                    feeder = threading.Thread(target=drip)
                    feeder.start()
                    try:
                        started = time.monotonic()
                        with self.assertRaises(ai_client.TimeoutAIError):
                            ai_client.request_completion(CFG, "primary", [], timeout_seconds=.2)
                        self.assertLess(time.monotonic() - started, .65)
                    finally:
                        stop.set()
                        feeder.join()
                        response.close()

    def test_stalled_open_and_nonempty_truncated_answer(self):
        with tempfile.TemporaryDirectory() as d, policy_scope(PolicyStore(Path(d))):
            def stalled(*args, **kwargs):
                time.sleep(.8)
                return io.BytesIO(b"{}")
            with patch("urllib.request.urlopen", side_effect=stalled):
                started = time.monotonic()
                with self.assertRaises(ai_client.TimeoutAIError):
                    ai_client.request_completion(CFG, "primary", [], timeout_seconds=.1)
                self.assertLess(time.monotonic() - started, .5)
            data = {"choices": [{"message": {"content": "unfinished"}, "finish_reason": "length"}]}
            with patch("urllib.request.urlopen", return_value=io.BytesIO(json.dumps(data).encode())):
                with self.assertRaises(ai_client.TruncatedAIError):
                    ai_client.send_messages(CFG, "primary", [])

    def test_profiles_fit_without_splitting_an_instruction(self):
        profiles = validate_profiles([dict(login="user" + str(i), prompt="a" * 10000) for i in range(41)])
        result = related_context(profiles, " ".join(p["login"] for p in profiles))
        self.assertIn("a" * 10000, result.prompt)
        self.assertLess(len(result.prompt), 400000)

    def test_disabled_cards_and_deleted_coauthor(self):
        for flag in (0, "0", "off", "no", "invalid"):
            result = parse_import_cards(json.dumps([{"name": "Card", "meaning": "test", "enabled": flag}]))
            self.assertFalse(result.cards and result.cards[0]["enabled"])
        buf = autonomous.ChatBuffer()
        for i, author in enumerate(("alice", "bob"), 1):
            buf.add_irc(f"@id=m{i};user-id={i} :{author}!a@b PRIVMSG #room :Куда идти?",
                        "room", "helper", 100+i, autonomous.AutoSettings())
        self.assertEqual(buf.unique_authors(buf.messages), {"alice", "bob"})
        buf.moderate(ModerationEvent("message", message_id="m2"), 103)
        self.assertEqual(buf.unique_authors(buf.messages), {"alice"})

    def test_channel_quota_preserves_parallel_reservations_and_expires_text(self):
        with tempfile.TemporaryDirectory() as d:
            def make(channel, now):
                auto = autonomous.Autonomous(dict(CFG, TWITCH_CHANNEL=channel), Path(d),
                                             emit=lambda _: None, clock=lambda: now)
                self.addCleanup(auto.close)
                return auto
            a, b = make("room", 100), make("room", 101)
            a.reserve("first")
            b.reserve("second")
            other = make("other", 102)
            self.assertFalse(other.quota)
            other.reserve("other message")
            self.assertEqual(make("room", 105).quota, [100, 101])
            self.assertFalse(make("room", 5000).last_text)

    def test_legacy_masked_source_not_used_and_latest_by_send_time(self):
        with tempfile.TemporaryDirectory() as d:
            h = MessageHistory(Path(d))
            h.add("autonomous", "sent", channel="room", viewer="alice", sent_text="@alice previous",
                  context={"basis": [1], "conversation": [dict(sequence=1, author="alice", message_id=HIDDEN_DATA)]})
            self.assertFalse(h.recent_public_replies("room", time.time()))
            first = h.add("reward", "generating")
            h.add("reward", "sent")
            h.update(first, "sent")
            self.assertEqual(h.page(session=h.session, status="sent", limit=1)["rows"][0]["id"], first)


class LiveSessionTests(unittest.IsolatedAsyncioTestCase):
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

        def mock(obj, name, *args, **kwargs):
            context = patch.object(obj, name, *args, **kwargs)
            self.addCleanup(context.stop)
            return context.start()

        mock(bot, "ROOT", self.root)
        mock(bot, "get_access_token", return_value="fake")
        mock(bot, "fetch_channel_info", return_value={})
        mock(bot.asyncio, "open_connection", AsyncMock(return_value=(self.reader, self.writer)))
        mock(bot.RewardListener, "prepare", AsyncMock())
        mock(bot.RewardListener, "_token", AsyncMock(return_value="fake"))
        mock(bot.RewardListener, "run", receive)
        self.ai = mock(bot, "call_ai", return_value="first answer")
        self.app = bot.Bot(CFG)
        original = self.app.worker

        async def worker(w, q):
            self.queue = q
            await original(w, q)

        mock(self.app, "worker", worker)
        self.session = asyncio.create_task(self.app.connection())
        await self.until(lambda: self.listener is not None)
        await self.sync(":tmi.twitch.tv ROOMSTATE #room")

    async def asyncTearDown(self):
        self.release.set()
        self.reader.feed_eof()
        await asyncio.wait_for(self.session, 5)
        self.app.autonomous.close()

    async def until(self, condition):
        async def wait():
            while not condition():
                await asyncio.sleep(.005)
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
        await asyncio.wait_for(self.queue.join(), 5)

    def statuses(self):
        return {r['redemption_id']: r['status'] for r in self.app.history.page(kind="reward")['rows']}

    notice = "@msg-id=msg_duplicate :tmi.twitch.tv NOTICE #room :duplicate"

    async def test_stop_does_not_wait_for_pending_twitch_login(self):
        started = threading.Event()
        def wait_login(*args):
            started.set()
            self.release.wait(4)
            return "fake"
        other = bot.Bot(CFG)
        with patch.object(bot, "get_access_token", wait_login):
            task = asyncio.create_task(other.run())
            try:
                await self.until(started.is_set)
                other.request_stop()
                await asyncio.wait_for(task, .7)
            finally:
                self.release.set()

    async def test_timeout_unblocks_chat_writer(self):
        async def hold():
            await asyncio.Event().wait()
        self.writer.drain.side_effect = hold
        with patch.object(bot, "IRC_WRITE_TIMEOUT", .05, create=True):
            with self.assertRaises(asyncio.TimeoutError):
                await asyncio.wait_for(self.app.say(self.writer,
                    "@bob сейчас не получается ответить, попробуй позже."), .6)
        self.assertTrue(self.writer.close.called)
        self.assertFalse(self.app._say_lock.locked())

    async def test_interrupt_during_acceptance_reconciles_queued_row(self):
        started = asyncio.Event()
        resume = asyncio.Event()
        original = self.app.history_add
        async def hold(*args, **kwargs):
            rid = await original(*args, **kwargs)
            started.set()
            await resume.wait()
            return rid
        with patch.object(self.app, "history_add", hold):
            task = asyncio.create_task(self.reward())
            await asyncio.wait_for(started.wait(), 3)
            task.cancel()
            resume.set()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertEqual(self.statuses()["one"], "cancelled")

    async def test_notice_during_drain_and_ambiguous_second_send(self):
        async def delayed():
            if self.writer.write.call_args.args[0].startswith(b"PRIVMSG"):
                await self.sync(self.notice)
        self.writer.drain.side_effect = delayed
        await self.reward()
        self.assertEqual(self.statuses()["one"], "send_error")
        self.assertFalse(self.app.histories)
        self.writer.drain.side_effect = None
        await self.reward("two")
        self.writer.drain.side_effect = delayed
        await self.reward("three")
        self.assertEqual(self.statuses()["two"], "delivery_unknown")
        self.assertEqual(self.statuses()["three"], "delivery_unknown")

    async def test_late_rejection_does_not_feed_next_request(self):
        await self.reward()
        await self.sync(self.notice)
        await self.reward("two")
        self.assertFalse(self.ai.call_args.kwargs["history"])
        self.assertEqual(self.statuses()["one"], "send_error")

    async def test_notice_after_service_does_not_blame_reward(self):
        await self.reward()
        self.app.last_sent = 0
        await self.app.say(self.writer, "@bob сейчас не получается ответить, попробуй позже.")
        await self.sync(self.notice)
        self.assertEqual(self.statuses()["one"], "delivery_unknown")

    async def test_clear_while_registering(self):
        original = self.app.history_add

        async def add(status, **values):
            result = await original(status, **values)
            if status == 'queued':
                await self.sync('@target-user-id=42 :tmi.twitch.tv CLEARCHAT #room :alice')
            return result
        with patch.object(self.app, "history_add", add):
            await self.reward()
        self.ai.assert_not_called()
        self.assertEqual(self.statuses()["one"], "cancelled")

    async def test_clear_during_snapshot_and_non_anchor_moderation(self):
        for rid, event in (("one", "@target-msg-id=anchor :tmi.twitch.tv CLEARMSG #room :old"),
                           ("two", "@target-msg-id=extra :tmi.twitch.tv CLEARMSG #room :old"),
                           ("three", ":tmi.twitch.tv CLEARCHAT #room :bob")):
            self.release.clear()
            started = threading.Event()
            self.app.history.add("autonomous", "sent", channel="room", viewer="alice", viewer_id="42",
                                 sent_text="@alice previous", context={"basis": [1], "conversation": [
                                     dict(sequence=1, author="alice", user_id="42", text="old", message_id="anchor"),
                                     dict(sequence=2, author="bob", user_id="43", text="other", message_id="extra")]})
            original = self.app.history.recent_public_replies

            def pause(*args, **kwargs):
                started.set()
                if not self.release.wait(5):
                    raise AssertionError("snapshot stalled")
                return original(*args, **kwargs)
            with patch.object(self.app.history, 'recent_public_replies', pause):
                task = asyncio.create_task(self.reward(rid))
                await self.until(started.is_set)
                await self.sync(event)
                self.release.set()
                await task
            self.assertEqual(self.statuses()[rid], "cancelled")
            self.ai.assert_not_called()

    async def test_failed_intake_never_publishes_and_has_recovery_path(self):
        with patch.object(self.app.history, "add", return_value=None):
            await self.reward()
        self.ai.assert_not_called()
        restarted = bot.Bot(CFG)
        try:
            self.assertEqual(restarted.history.page(status="refund_check")["rows"][0]["redemption_id"], "one")
        finally:
            restarted.autonomous.close()

    async def test_locked_stop_recovers_all_terminal_statuses_once(self):
        journal = self.app.history
        journal.write_timeout = .05
        ids = [journal.add("reward", state, channel="room", redemption_id=str(i))
               for i, state in enumerate(("queued", "queued", "generating"))]
        lock = sqlite3.connect(journal.path)
        try:
            lock.execute("BEGIN IMMEDIATE")
            for record_id in ids:
                await self.app.history_update(record_id, "cancelled")
        finally:
            lock.close()
        restarted = bot.Bot(CFG)
        try:
            restarted.history.recover_rewards()
            rows = restarted.history.page(kind="reward")["rows"]
            self.assertCountEqual([row["id"] for row in rows], ids)
            self.assertEqual({row["status"] for row in rows}, {"cancelled"})
            self.assertFalse(list((journal.path.parent / ".reward-recovery").glob("*.json")))
        finally:
            restarted.autonomous.close()

    async def test_unrelated_rejection_during_snapshot_keeps_reward(self):
        original = bot.for_reward
        started = threading.Event()
        def pause(*args, **kwargs):
            started.set()
            self.release.wait(5)
            return original(*args, **kwargs)
        with patch.object(bot, "for_reward", pause):
            task = asyncio.create_task(self.reward())
            await self.until(started.is_set)
            self.app._forget_send(bot.SendAttempt(time.monotonic(), "unrelated", None, "other"))
            self.release.set()
            await task
        self.assertEqual(self.statuses()["one"], "sent")

    async def test_failed_refusal_intake_does_not_send_without_history(self):
        with patch.object(self.app.history, "add", return_value=None), patch.object(
                self.app, "refusal_for", return_value=(bot.PRIVACY_REFUSAL, "privacy")):
            await self.reward()
        self.assertFalse(any(c.args[0].startswith(b"PRIVMSG") for c in self.writer.write.call_args_list))
        self.app.history.recover_rewards()
        self.assertEqual(self.statuses()["one"], "error")

    async def test_drain_error_with_ban_keeps_delivery_uncertain(self):
        async def drain():
            if self.writer.write.call_args.args[0].startswith(b"PRIVMSG"):
                await self.sync(":tmi.twitch.tv CLEARCHAT #room :alice")
                raise OSError("disconnected")
        self.writer.drain.side_effect = drain
        await self.reward()
        self.assertEqual(self.statuses()["one"], "send_error")

    async def test_autonomous_disconnect_during_write_finishes_history(self):
        fixture = pipeline.PublicationReservationTests()
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        entered = asyncio.Event()

        async def hold():
            entered.set()
            await asyncio.Event().wait()
        fixture.writer.drain.side_effect = hold
        job = asyncio.create_task(fixture.execute())
        await asyncio.wait_for(entered.wait(), 5)
        fixture.controller.disconnect()
        job.cancel()
        await asyncio.gather(job, return_exceptions=True)
        self.assertEqual(fixture.history.page()['rows'][0]['status'], "send_error")
        self.assertTrue(fixture.history.safety_recent()[0]["twitch_attempted"])

    async def test_quiet_chat_sends_keepalive_ping_and_preserves_autonomous_buffer(self):
        reader = asyncio.StreamReader()
        writer = Mock(drain=AsyncMock(), wait_closed=AsyncMock())
        autonomous.save_settings(self.root / "autonomous.json", autonomous.AutoSettings(enabled=True))
        app = bot.Bot(CFG)
        self.addCleanup(app.autonomous.close)
        with patch.object(bot.asyncio, "open_connection", AsyncMock(return_value=(reader, writer))), \
                patch.object(bot, "IRC_PING_INTERVAL", .04), \
                patch.object(bot, "IRC_PONG_TIMEOUT", .5):
            task = asyncio.create_task(app.connection())
            try:
                await self.until(lambda: any(c.args[0].startswith(b"JOIN #room") for c in writer.write.call_args_list))
                reader.feed_data(b":tmi.twitch.tv ROOMSTATE #room\r\n"
                                 b"@id=m1;user-id=1 :alice!a@b PRIVMSG #room :Quiet chat message\r\n")
                await self.until(lambda: len(app.autonomous.buffer.messages) == 1)
                await self.until(lambda: any(c.args[0] == b"PING :tmi.twitch.tv\r\n"
                                             for c in writer.write.call_args_list))
                reader.feed_data(b":tmi.twitch.tv PONG tmi.twitch.tv :tmi.twitch.tv\r\n")
                await asyncio.sleep(.02)
                self.assertFalse(task.done())
                self.assertEqual(len(app.autonomous.buffer.messages), 1)
                self.assertEqual(app.autonomous.buffer.messages[0]["text"], "Quiet chat message")
            finally:
                reader.feed_eof()
                await asyncio.wait_for(task, 5)

    async def test_dead_irc_without_pong_times_out_after_keepalive_ping(self):
        reader = asyncio.StreamReader()
        writer = Mock(drain=AsyncMock(), wait_closed=AsyncMock())
        app = bot.Bot(CFG)
        self.addCleanup(app.autonomous.close)
        with patch.object(bot.asyncio, "open_connection", AsyncMock(return_value=(reader, writer))), \
                patch.object(bot, "IRC_PING_INTERVAL", .04), \
                patch.object(bot, "IRC_PONG_TIMEOUT", .05):
            with self.assertRaises(asyncio.TimeoutError):
                await asyncio.wait_for(app.connection(), 2)
        self.assertTrue(any(c.args[0] == b"PING :tmi.twitch.tv\r\n" for c in writer.write.call_args_list))
