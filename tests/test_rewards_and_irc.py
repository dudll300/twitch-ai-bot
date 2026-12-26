"""Core reward delivery, IRC protocol, EventSub, graceful stop and HTTP deadline tests."""

import asyncio
import http.client
import http.server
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
import irc
import rewards
import testing
import twitch_auth
import worker
from reward_worker import wait_for_rewards
from safety_settings import PolicyStore, policy_scope


CFG = dict(
    TWITCH_CHANNEL="room",
    TWITCH_CLIENT_ID="demo",
    TWITCH_BOT_NAME="helper",
    TWITCH_REWARD_TITLE="Ask",
    AI_BASE_URL="https://example.invalid/v1",
    AI_CHAT_URL="https://example.invalid/v1/chat/completions",
    AI_MODEL="primary",
    AI_API_KEY="fixture-only-secret-key",
    AI_FALLBACK_MODELS="backup",
)


def _json_resp(content, *, finish_reason="stop"):
    return io.BytesIO(
        json.dumps({"choices": [{"message": {"content": content}, "finish_reason": finish_reason}]}).encode("utf-8")
    )


class _LocalAIHandler(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        if length:
            self.rfile.read(length)
        if self.path == "/chunked":
            body = json.dumps({"choices": [{"message": {"content": "Ответ чанками"}}]}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            mid = len(body) // 2
            for part in (body[:mid], body[mid:]):
                self.wfile.write(f"{len(part):x}\r\n".encode("ascii") + part + b"\r\n")
            self.wfile.write(b"0\r\n\r\n")
        elif self.path == "/large":
            payload = {"choices": [{"message": {"content": "Большой ответ"}}], "padding": "x" * 90000}
            body = json.dumps(payload).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path == "/error503":
            body = b'{"error":{"message":"upstream busy"}}'
            self.send_response(503)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            body = json.dumps({"choices": [{"message": {"content": "Обычный ответ"}}]}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    def log_message(self, *args):
        pass


class HTTPTransportAndRouterTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = http.server.HTTPServer(("127.0.0.1", 0), _LocalAIHandler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def test_real_http_content_length_chunked_large_and_errors(self):
        with tempfile.TemporaryDirectory() as td, policy_scope(PolicyStore(Path(td))):
            for path, expected in (
                ("/v1/chat/completions", "Обычный ответ"),
                ("/chunked", "Ответ чанками"),
                ("/large", "Большой ответ"),
            ):
                cfg = {"AI_CHAT_URL": f"http://127.0.0.1:{self.port}{path}", "AI_API_KEY": "sk-test"}
                self.assertEqual(
                    ai_client.request_completion(cfg, "primary", [{"role": "user", "content": "Привет"}]),
                    expected,
                )
            err_cfg = {"AI_CHAT_URL": f"http://127.0.0.1:{self.port}/error503", "AI_API_KEY": "sk-test"}
            with self.assertRaises(ai_client.TemporaryAIError):
                ai_client.request_completion(err_cfg, "primary", [{"role": "user", "content": "Привет"}])
            bodyless = urllib.error.HTTPError("https://provider.invalid/v1", 503, "busy", {}, None)
            with patch("urllib.request.urlopen", side_effect=bodyless):
                with self.assertRaises(ai_client.TemporaryAIError):
                    ai_client.request_completion(err_cfg, "primary", [{"role": "user", "content": "Привет"}])

    def test_real_socket_wall_clock_deadline_for_200_and_503(self):
        for status in (200, 503):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as td, \
                    policy_scope(PolicyStore(Path(td))), patch("urllib.request.urlopen") as opener:
                client, server = socket.socketpair()
                with client, server:
                    client.settimeout(0.2)
                    server.sendall(f"HTTP/1.1 {status} Test\r\nContent-Length: 30\r\n\r\n".encode())
                    response = http.client.HTTPResponse(client)
                    response.begin()
                    if status == 200:
                        opener.return_value = response
                    else:
                        opener.side_effect = urllib.error.HTTPError(CFG["AI_CHAT_URL"], status, "err", {}, response)
                    stop = threading.Event()

                    def drip():
                        for _ in range(30):
                            if stop.wait(0.03):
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
                            ai_client.request_completion(CFG, "primary", [], timeout_seconds=0.2)
                        self.assertLess(time.monotonic() - started, 0.65)
                    finally:
                        stop.set()
                        feeder.join()
                        response.close()

    def test_oversized_responses_and_truncated_or_think_outputs_rejected(self):
        oversized = b'{"data":[]}' + b" " * (5 * 1024 * 1024)
        with self.assertRaises(twitch_auth.TemporaryTwitchError):
            twitch_auth._oauth_json(io.BytesIO(oversized))
        with patch("urllib.request.urlopen", return_value=io.BytesIO(oversized)):
            with self.assertRaises(twitch_auth.TemporaryTwitchError):
                rewards.api_json("/channels", "demo", "fake")
            with self.assertRaises(RuntimeError):
                testing.fetch_models(testing.Credentials("https://example.invalid", "fake"))
        with tempfile.TemporaryDirectory() as td, policy_scope(PolicyStore(Path(td))):
            with patch("urllib.request.urlopen", return_value=_json_resp("unfinished", finish_reason="length")):
                with self.assertRaises(ai_client.TruncatedAIError):
                    ai_client.send_messages(CFG, "primary", [])
            with patch("urllib.request.urlopen", return_value=_json_resp("<think>secret</think>Ответ")):
                with self.assertRaises(ai_client.TemporaryAIError):
                    ai_client.send_messages(CFG, "primary", [])

    def test_router_fallback_cooldown_auth_error_and_shared_deadline(self):
        router = bot.AIModelRouter()
        err503 = urllib.error.HTTPError(CFG["AI_CHAT_URL"], 503, "down", {}, io.BytesIO(b""))
        err401 = urllib.error.HTTPError(CFG["AI_CHAT_URL"], 401, "auth", {}, io.BytesIO(b""))
        with tempfile.TemporaryDirectory() as td, policy_scope(PolicyStore(Path(td))):
            # 3 primary failures trigger cooldown and fall back to backup.
            with patch("urllib.request.urlopen", side_effect=[err503, _json_resp("ok1"),
                                                              err503, _json_resp("ok2"),
                                                              err503, _json_resp("ok3"),
                                                              _json_resp("ok4")]) as opener:
                for expected in ("ok1", "ok2", "ok3", "ok4"):
                    self.assertEqual(router.ask(CFG, "alice", "Привет"), expected)
                # 4th ask skipped primary while on cooldown (1 call instead of 2).
                self.assertEqual(opener.call_count, 7)
            # 401 is terminal and must not fall back.
            router2 = bot.AIModelRouter()
            with patch("urllib.request.urlopen", side_effect=[err401]) as opener:
                with self.assertRaises(RuntimeError):
                    router2.ask(CFG, "alice", "Привет")
                self.assertEqual(opener.call_count, 1)
            # Expired deadline blocks starting another model.
            with patch("urllib.request.urlopen") as opener:
                with self.assertRaises(RuntimeError):
                    router2.ask(CFG, "alice", "Привет", deadline=time.monotonic() - 1)
                opener.assert_not_called()


class IRCAndEventSubProtocolTests(unittest.TestCase):
    def test_irc_ping_payload_and_spoofed_chat_command(self):
        for raw in (
            "PING :tmi.twitch.tv",
            "@tag=1 :tmi.twitch.tv PING :token",
            "PING tmi.twitch.tv",
        ):
            msg = irc.parse_irc(raw)
            self.assertEqual(msg.command, "PING")
            self.assertTrue(irc.pong_payload(msg))
        spoof = irc.parse_irc(":viewer!u@h PRIVMSG #room :PING :fake\r\n")
        self.assertIsNone(spoof)
        chat = irc.parse_irc(":viewer!u@h PRIVMSG #room :CLEARCHAT #room :other")
        self.assertEqual(chat.command, "PRIVMSG")
        self.assertIsNone(irc.moderation_event(":viewer!u@h PRIVMSG #room :CLEARCHAT #room :other", "room"))

    def test_eventsub_failed_callback_retries_then_deduplicates_and_revocation_is_terminal(self):
        async def run():
            with tempfile.TemporaryDirectory() as td:
                cb = AsyncMock(side_effect=OSError("transient"))
                listener = rewards.RewardListener("demo", "room", Path(td) / "tok", cb, reward_title="Ask")
                payload = {"event": dict(id="red-1", user_login="alice", user_input="hi", reward={"title": "Ask"})}
                with self.assertRaises(OSError):
                    await listener.handle_notification(payload)
                cb.side_effect = None
                await listener.handle_notification(payload)
                await listener.handle_notification(payload)
                self.assertEqual(cb.await_count, 2)
                # Empty input or mismatched title never calls callback.
                await listener.handle_notification({"event": dict(id="red-2", user_login="alice", user_input="  ", reward={"title": "Ask"})})
                await listener.handle_notification({"event": dict(id="red-3", user_login="alice", user_input="hi", reward={"title": "Other"})})
                self.assertEqual(cb.await_count, 2)

        asyncio.run(run())


class LiveRewardSessionTests(unittest.IsolatedAsyncioTestCase):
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
            ctx = patch.object(obj, name, *args, **kwargs)
            self.addCleanup(ctx.stop)
            return ctx.start()

        mock(bot, "ROOT", self.root)
        mock(bot, "get_access_token", return_value="fake")
        mock(bot, "fetch_channel_info", return_value={})
        mock(bot.asyncio, "open_connection", AsyncMock(return_value=(self.reader, self.writer)))
        mock(bot.RewardListener, "prepare", AsyncMock())
        mock(bot.RewardListener, "_token", AsyncMock(return_value="fake"))
        mock(bot.RewardListener, "run", receive)
        self.ai = mock(bot, "call_ai", return_value="first answer")
        self.app = bot.Bot(CFG)
        self.queue = None
        self._worker_task = None
        original = self.app.worker

        async def tracked_worker(w, q):
            self.queue = q
            self._worker_task = asyncio.current_task()
            await original(w, q)

        mock(self.app, "worker", tracked_worker)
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

    notice = "@msg-id=msg_duplicate :tmi.twitch.tv NOTICE #room :duplicate"

    async def test_notice_during_drain_and_ambiguous_second_send(self):
        async def delayed():
            if self.writer.write.call_args.args[0].startswith(b"PRIVMSG"):
                await self.sync(self.notice)
        self.writer.drain.side_effect = delayed
        await self.reward("one")
        self.assertEqual(self.statuses()["one"], "send_error")
        self.assertFalse(self.app.histories)
        self.writer.drain.side_effect = None
        await self.reward("two")
        self.writer.drain.side_effect = delayed
        await self.reward("three")
        self.assertEqual(self.statuses()["two"], "delivery_unknown")
        self.assertEqual(self.statuses()["three"], "delivery_unknown")

    async def test_late_rejection_clears_ram_and_service_notice_does_not_blame_reward(self):
        await self.reward("one")
        await self.sync(self.notice)
        await self.reward("two")
        self.assertFalse(self.ai.call_args.kwargs["history"])
        self.assertEqual(self.statuses()["one"], "send_error")
        self.app.last_sent = 0
        await self.app.say(self.writer, "@bob сейчас не получается ответить, попробуй позже.")
        await self.sync(self.notice)
        self.assertEqual(self.statuses()["two"], "delivery_unknown")

    async def test_failed_intake_never_publishes_and_recovers_on_restart(self):
        with patch.object(self.app.history, "add", return_value=None):
            await self.reward("one")
        self.ai.assert_not_called()
        restarted = bot.Bot(CFG)
        try:
            self.assertEqual(restarted.history.page(status="refund_check")["rows"][0]["redemption_id"], "one")
        finally:
            restarted.autonomous.close()

    async def test_locked_stop_recovers_all_terminal_statuses(self):
        journal = self.app.history
        journal.write_timeout = 0.05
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
        finally:
            restarted.autonomous.close()

    async def test_drain_timeout_and_drain_cancel_preserve_uncertain_delivery(self):
        async def hold():
            await asyncio.Event().wait()
        self.writer.drain.side_effect = hold
        with patch.object(bot, "IRC_WRITE_TIMEOUT", 0.05, create=True):
            with self.assertRaises(asyncio.TimeoutError):
                await asyncio.wait_for(
                    self.app.say(self.writer, "@bob сейчас не получается ответить, попробуй позже."), 0.6
                )
        self.assertFalse(self.app._say_lock.locked())

        # Cancellation mid-drain marks send_error, never plain cancelled.
        entered = asyncio.Event()

        async def slow_drain():
            entered.set()
            await asyncio.Event().wait()

        w2 = Mock(drain=slow_drain)
        q2 = asyncio.Queue()
        q2.put_nowait(("alice", "42", "hi", "drain-cancel"))
        other = bot.Bot(CFG)
        try:
            task = asyncio.create_task(other.worker(w2, q2))
            await asyncio.wait_for(entered.wait(), 3)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            rows = [r for r in other.history.page()["rows"] if r["redemption_id"] == "drain-cancel"]
            self.assertEqual(rows[0]["status"], "send_error")
        finally:
            other.autonomous.close()

    async def test_stop_does_not_wait_for_pending_login_and_stdin_watcher_works(self):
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
                await asyncio.wait_for(task, 0.7)
            finally:
                self.release.set()

        fake_bot = Mock()
        with patch.object(worker, "parent_input", return_value=io.BytesIO(b"STOP\n")):
            worker._start_stdin_stop_watcher(fake_bot)
            deadline = time.monotonic() + 2.0
            while not fake_bot.request_stop.called and time.monotonic() < deadline:
                time.sleep(0.01)
            fake_bot.request_stop.assert_called_once()

    async def test_irc_keepalive_ping_preserves_quiet_chat_and_times_out_dead_socket(self):
        reader = asyncio.StreamReader()
        writer = Mock(drain=AsyncMock(), wait_closed=AsyncMock())
        autonomous.save_settings(self.root / "autonomous.json", autonomous.AutoSettings(enabled=True))
        app = bot.Bot(CFG)
        self.addCleanup(app.autonomous.close)
        with patch.object(bot.asyncio, "open_connection", AsyncMock(return_value=(reader, writer))), \
                patch.object(bot, "IRC_PING_INTERVAL", 0.04), \
                patch.object(bot, "IRC_PONG_TIMEOUT", 0.5):
            task = asyncio.create_task(app.connection())
            try:
                await self.until(lambda: any(c.args[0].startswith(b"JOIN #room") for c in writer.write.call_args_list))
                reader.feed_data(b":tmi.twitch.tv ROOMSTATE #room\r\n"
                                 b"@id=m1;user-id=1 :alice!a@b PRIVMSG #room :Quiet chat\r\n")
                await self.until(lambda: len(app.autonomous.buffer.messages) == 1)
                await self.until(lambda: any(c.args[0] == b"PING :tmi.twitch.tv\r\n"
                                             for c in writer.write.call_args_list))
                reader.feed_data(b":tmi.twitch.tv PONG tmi.twitch.tv :tmi.twitch.tv\r\n")
                await asyncio.sleep(0.02)
                self.assertFalse(task.done())
                self.assertEqual(len(app.autonomous.buffer.messages), 1)
            finally:
                reader.feed_eof()
                await asyncio.wait_for(task, 5)

        dead_reader = asyncio.StreamReader()
        dead_writer = Mock(drain=AsyncMock(), wait_closed=AsyncMock())
        dead_app = bot.Bot(CFG)
        self.addCleanup(dead_app.autonomous.close)
        with patch.object(bot.asyncio, "open_connection", AsyncMock(return_value=(dead_reader, dead_writer))), \
                patch.object(bot, "IRC_PING_INTERVAL", 0.04), \
                patch.object(bot, "IRC_PONG_TIMEOUT", 0.05):
            with self.assertRaises(asyncio.TimeoutError):
                await asyncio.wait_for(dead_app.connection(), 2)


class StandaloneConnectionLifecycleTests(unittest.TestCase):
    def test_durable_intake_worker_crash_stops_connection_and_join_gates_privmsg(self):
        async def run():
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                writer = Mock(drain=AsyncMock(), wait_closed=AsyncMock())
                reader = asyncio.StreamReader()
                with (
                    patch.object(bot, "ROOT", root),
                    patch.object(bot, "get_access_token", return_value="fake"),
                    patch.object(bot, "fetch_channel_info", return_value={}),
                    patch.object(bot.asyncio, "open_connection", AsyncMock(return_value=(reader, writer))),
                    patch.object(bot.RewardListener, "prepare", AsyncMock()),
                    patch.object(bot.RewardListener, "_token", AsyncMock(return_value="fake")),
                ):
                    controller = bot.Bot(CFG)
                    ready = asyncio.Event()

                    async def receive(listener):
                        await listener.on_question("alice", "42", "hello", "one")
                        await listener.on_question("bob", "43", "world", "two")
                        ready.set()
                        await asyncio.Event().wait()

                    async def failing_worker(w, q):
                        await ready.wait()
                        self.assertEqual(len(controller.history.page()["rows"]), 2)
                        raise RuntimeError("worker crashed")

                    with patch.object(bot.RewardListener, "run", receive), \
                            patch.object(controller, "worker", failing_worker):
                        with self.assertRaisesRegex(RuntimeError, "worker crashed"):
                            await asyncio.wait_for(controller.connection(), 3)
                    rows = controller.history.page()["rows"]
                    self.assertEqual(len(rows), 2)
                    self.assertTrue(all(r["status"] == "cancelled" for r in rows))
                    controller.autonomous.close()

                    # Say waits until channel JOIN is confirmed.
                    reader2 = asyncio.StreamReader()
                    writer2 = Mock(drain=AsyncMock(), wait_closed=AsyncMock())
                    with patch.object(bot.asyncio, "open_connection", AsyncMock(return_value=(reader2, writer2))), \
                            patch.object(bot, "call_ai", return_value="ready answer"):
                        c2 = bot.Bot(CFG)

                        async def recv_one(listener):
                            await listener.on_question("alice", "42", "hi", "join-1")
                            await asyncio.Event().wait()

                        with patch.object(bot.RewardListener, "run", recv_one):
                            task = asyncio.create_task(c2.connection())
                            await asyncio.sleep(0.12)
                            self.assertFalse(any(c.args[0].startswith(b"PRIVMSG") for c in writer2.write.call_args_list))
                            reader2.feed_data(b":helper!helper@helper.tmi.twitch.tv JOIN #room\r\n")
                            deadline = time.monotonic() + 3
                            while "42" not in c2.histories and time.monotonic() < deadline:
                                await asyncio.sleep(0.01)
                            self.assertTrue(any(c.args[0].startswith(b"PRIVMSG") for c in writer2.write.call_args_list))
                            reader2.feed_eof()
                            await asyncio.wait_for(task, 3)
                        c2.autonomous.close()

        asyncio.run(run())


if __name__ == "__main__":
    unittest.main()
