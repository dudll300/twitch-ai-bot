"""Regression tests for technical audit fixes (R01-R07, R10, M01-M03, M08, T01-T02, A01, A06-A08, C07-C08, U01, U05-U06)."""

import asyncio
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import time
import unittest
from unittest.mock import AsyncMock, Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

try:
    from PySide6.QtWidgets import QApplication, QMessageBox
    import gui
    HAS_QT = True
except ImportError:
    QApplication = QMessageBox = gui = None
    HAS_QT = False

import ai_client
import autonomous
import bot
import local_context
import settings
import twitch_auth
import worker
from conversation_scene import is_substantive_answer
from irc import ModerationEvent
from local_context_builder import parse_import_cards
from message_history import MessageHistory
from participation import _viewer_messages
from profiles import validate_profiles
from rewards import RewardListener
from safety_settings import PolicyStore, policy_scope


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
# Synthetic UUIDv4 whose trailing digits pass the Luhn card regex.
LUHN_UUID = "1b7300fe-ca06-4791-8916-073401166833"


class HistoryModerationAndRefundTests(unittest.TestCase):
    def test_m01_preserves_luhn_uuid_ids_for_restart_cache_and_clearmsg(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            h = MessageHistory(root, clock=lambda: 1000)
            h.add("reward", "generating", redemption_id=LUHN_UUID, question="Карта 4111-1111-1111-1111")
            reopened = MessageHistory(root)
            self.assertIn(LUHN_UUID, reopened.recent_redemption_ids())
            row = reopened.page()["rows"][0]
            self.assertEqual(row["redemption_id"], LUHN_UUID)
            self.assertIn("[Скрыто: личные данные]", row["question"])

            h.add(
                "autonomous",
                "sent",
                channel="room",
                viewer="alice",
                viewer_id="42",
                sent_text="@alice hello",
                context={
                    "conversation": [
                        dict(sequence=1, author="alice", user_id="42", message_id=LUHN_UUID, text="hey")
                    ],
                    "basis": [1],
                },
            )
            self.assertEqual(len(h.recent_public_replies("room", 1010)), 1)
            h.note_moderation("room", ModerationEvent("message", message_id=LUHN_UUID))
            self.assertTrue(h.flush_moderation())
            self.assertEqual(len(MessageHistory(root).recent_public_replies("room", 1010)), 0)

    def test_r10_refund_check_deduplicates_retries_and_detail_knows_delivered(self):
        with tempfile.TemporaryDirectory() as td:
            h = MessageHistory(Path(td), clock=lambda: 1000)
            first_id = h.add("reward", "skipped", redemption_id="retry-fail")
            second_id = h.add("reward", "error", redemption_id="retry-fail")
            rows = [r for r in h.page(status="refund_check")["rows"] if r["redemption_id"] == "retry-fail"]
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["id"], second_id)
            self.assertFalse(h.detail(first_id)["redemption_delivered"])

            ok_skip = h.add("reward", "skipped", redemption_id="retry-ok")
            h.add("reward", "sent", redemption_id="retry-ok")
            self.assertEqual([r for r in h.page(status="refund_check")["rows"] if r["redemption_id"] == "retry-ok"], [])
            self.assertTrue(h.detail(ok_skip)["redemption_delivered"])


class RewardReliabilityAndModerationTests(unittest.TestCase):
    def test_r03_failed_eventsub_callback_allows_retry(self):
        async def run():
            with tempfile.TemporaryDirectory() as td:
                callback = AsyncMock(side_effect=OSError("boom"))
                listener = RewardListener("demo", "room", Path(td) / "tok", callback, reward_title="Ask")
                event = {"event": dict(id="red-1", user_login="alice", user_input="hi", reward={"title": "Ask"})}
                with self.assertRaises(OSError):
                    await listener.handle_notification(event)
                callback.side_effect = None
                await listener.handle_notification(event)
                self.assertEqual(callback.await_count, 2)
                # Once succeeded, a subsequent duplicate is ignored.
                await listener.handle_notification(event)
                self.assertEqual(callback.await_count, 2)

        asyncio.run(run())

    def test_r01_r02_r04_durable_intake_worker_crash_detection_and_graceful_stop(self):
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
                    # R01 + R02: durable intake before disconnect, and worker crash stops connection.
                    controller = bot.Bot(CFG)
                    ready = asyncio.Event()

                    async def receive(listener):
                        await listener.on_question("alice", "42", "hello", "one")
                        await listener.on_question("bob", "43", "world", "two")
                        ready.set()
                        await asyncio.Event().wait()

                    async def failing_worker(w, q):
                        await ready.wait()
                        # Before crash/disconnect, both rewards are already durable in SQLite.
                        self.assertEqual(len(controller.history.page()["rows"]), 2)
                        raise RuntimeError("worker crashed")

                    with (
                        patch.object(bot.RewardListener, "run", receive),
                        patch.object(controller, "worker", failing_worker),
                    ):
                        with self.assertRaisesRegex(RuntimeError, "worker crashed"):
                            await asyncio.wait_for(controller.connection(), 3)
                    # Drain updated the existing 2 records to cancelled without duplicating them.
                    rows = controller.history.page()["rows"]
                    self.assertEqual(len(rows), 2)
                    self.assertTrue(all(r["status"] == "cancelled" for r in rows))
                    controller.autonomous.close()

                    # R04: request_stop cleanly exits Bot.run() and persists queued rewards as cancelled.
                    controller2 = bot.Bot(CFG)
                    queued_event = asyncio.Event()

                    async def receive2(listener):
                        await listener.on_question("alice", "42", "wait", "stop-1")
                        queued_event.set()
                        await asyncio.Event().wait()

                    async def idle_worker(w, q):
                        await asyncio.Event().wait()

                    with (
                        patch.object(bot.RewardListener, "run", receive2),
                        patch.object(controller2, "worker", idle_worker),
                    ):
                        run_task = asyncio.create_task(controller2.run())
                        await asyncio.wait_for(queued_event.wait(), 3)
                        controller2.request_stop()
                        await asyncio.wait_for(run_task, 3)
                    stop_rows = [r for r in controller2.history.page()["rows"] if r["redemption_id"] == "stop-1"]
                    self.assertEqual(len(stop_rows), 1)
                    self.assertEqual(stop_rows[0]["status"], "cancelled")

        asyncio.run(run())

    def test_r05_r06_m02_m03_join_gate_notice_rejection_and_moderation(self):
        async def run():
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                reader = asyncio.StreamReader()
                writer = Mock(drain=AsyncMock(), wait_closed=AsyncMock())
                with (
                    patch.object(bot, "ROOT", root),
                    patch.object(bot, "get_access_token", return_value="fake"),
                    patch.object(bot, "fetch_channel_info", return_value={}),
                    patch.object(bot.asyncio, "open_connection", AsyncMock(return_value=(reader, writer))),
                    patch.object(bot.RewardListener, "prepare", AsyncMock()),
                    patch.object(bot.RewardListener, "_token", AsyncMock(return_value="fake")),
                    patch.object(bot, "call_ai") as ai,
                ):
                    controller = bot.Bot(CFG)
                    controller.history.add(
                        "autonomous",
                        "sent",
                        channel="room",
                        viewer="alice",
                        viewer_id="42",
                        sent_text="@alice previous",
                        context={
                            "basis": [1],
                            "conversation": [
                                dict(sequence=1, author="alice", user_id="42", text="old", message_id="src-1")
                            ],
                        },
                    )
                    started, release = threading.Event(), threading.Event()
                    call_num = [0]

                    def fake_ai(*args, **kwargs):
                        call_num[0] += 1
                        if call_num[0] == 1:
                            started.set()
                            assert release.wait(5)
                            return "stale answer"
                        return "fresh answer"

                    ai.side_effect = fake_ai
                    send_second = asyncio.Event()

                    async def receive(listener):
                        await listener.on_question("alice", "42", "first", "red-first")
                        await send_second.wait()
                        await listener.on_question("alice", "42", "second", "red-second")
                        await asyncio.Event().wait()

                    async def until(pred):
                        while not pred():
                            await asyncio.sleep(0.01)

                    with patch.object(bot.RewardListener, "run", receive):
                        task = asyncio.create_task(controller.connection())
                        await asyncio.wait_for(until(started.is_set), 3)
                        # M02: unrelated CLEARMSG must NOT cancel red-first.
                        reader.feed_data(b"@target-msg-id=unrelated :tmi.twitch.tv CLEARMSG #room :nope\r\nPING :p1\r\n")
                        await asyncio.wait_for(
                            until(lambda: any(c.args[0].startswith(b"PONG :p1") for c in writer.write.call_args_list)),
                            3,
                        )
                        self.assertFalse(controller.deliveries["red-first"].cancel.is_set())
                        # M02: deleting src-1 MUST cancel red-first so stale answer is never sent.
                        reader.feed_data(b"@target-msg-id=src-1 :tmi.twitch.tv CLEARMSG #room :old\r\nPING :p2\r\n")
                        await asyncio.wait_for(
                            until(lambda: any(c.args[0].startswith(b"PONG :p2") for c in writer.write.call_args_list)),
                            3,
                        )
                        release.set()
                        await asyncio.wait_for(until(lambda: "red-first" not in controller.deliveries), 3)
                        self.assertFalse(any(c.args[0].startswith(b"PRIVMSG") for c in writer.write.call_args_list))

                        # R06: negative NOTICE downgrades sent record to send_error.
                        send_second.set()
                        await asyncio.wait_for(until(lambda: "42" in controller.histories), 3)
                        self.assertTrue(any(c.args[0].startswith(b"PRIVMSG") for c in writer.write.call_args_list))

                        reader.feed_data(b"@msg-id=msg_duplicate :tmi.twitch.tv NOTICE #room :dup\r\n")
                        # M03: login-only CLEARCHAT clears RAM history keyed by user_id "42".
                        reader.feed_data(b":tmi.twitch.tv CLEARCHAT #room :alice\r\nPING :p3\r\n")
                        await asyncio.wait_for(
                            until(lambda: any(c.args[0].startswith(b"PONG :p3") for c in writer.write.call_args_list)),
                            3,
                        )
                        self.assertNotIn("42", controller.histories)
                        second_rows = [r for r in controller.history.page()["rows"] if r["redemption_id"] == "red-second"]
                        self.assertEqual(second_rows[0]["status"], "send_error")

                        reader.feed_eof()
                        await asyncio.wait_for(task, 3)
                    controller.autonomous.close()

        asyncio.run(run())

    def test_r05_say_waits_for_channel_join_confirmation_before_privmsg(self):
        async def run():
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                reader = asyncio.StreamReader()
                writer = Mock(drain=AsyncMock(), wait_closed=AsyncMock())
                with (
                    patch.object(bot, "ROOT", root),
                    patch.object(bot, "get_access_token", return_value="fake"),
                    patch.object(bot, "fetch_channel_info", return_value={}),
                    patch.object(bot.asyncio, "open_connection", AsyncMock(return_value=(reader, writer))),
                    patch.object(bot.RewardListener, "prepare", AsyncMock()),
                    patch.object(bot.RewardListener, "_token", AsyncMock(return_value="fake")),
                    patch.object(bot, "call_ai", return_value="ready answer"),
                ):
                    controller = bot.Bot(CFG)

                    async def receive(listener):
                        await listener.on_question("alice", "42", "hello", "r05-1")
                        await asyncio.Event().wait()

                    async def until(pred):
                        while not pred():
                            await asyncio.sleep(0.01)

                    with patch.object(bot.RewardListener, "run", receive):
                        task = asyncio.create_task(controller.connection())
                        await asyncio.sleep(0.15)
                        # Without JOIN/366/ROOMSTATE or channel traffic, PRIVMSG must not be written.
                        self.assertFalse(any(c.args[0].startswith(b"PRIVMSG") for c in writer.write.call_args_list))
                        reader.feed_data(b":helper!helper@helper.tmi.twitch.tv JOIN #room\r\n")
                        await asyncio.wait_for(until(lambda: "42" in controller.histories), 3)
                        self.assertTrue(any(c.args[0].startswith(b"PRIVMSG") for c in writer.write.call_args_list))
                        reader.feed_eof()
                        await asyncio.wait_for(task, 3)
                    controller.autonomous.close()

        asyncio.run(run())

    def test_r07_cancellation_during_drain_marks_send_error_not_cancelled(self):
        async def run():
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                with patch.object(bot, "ROOT", root), patch.object(bot, "call_ai", return_value="hello"):
                    controller = bot.Bot(CFG)
                    queue = asyncio.Queue()
                    entered_drain = asyncio.Event()

                    async def slow_drain():
                        entered_drain.set()
                        await asyncio.Event().wait()

                    writer = Mock(drain=slow_drain)
                    queue.put_nowait(("alice", "42", "hi", "r07-1"))
                    task = asyncio.create_task(controller.worker(writer, queue))
                    await asyncio.wait_for(entered_drain.wait(), 3)
                    task.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await task
                    rows = [r for r in controller.history.page()["rows"] if r["redemption_id"] == "r07-1"]
                    self.assertEqual(rows[0]["status"], "send_error")
                    controller.autonomous.close()

        asyncio.run(run())

    def test_r04_worker_stdin_stop_watcher_triggers_stop(self):
        fake_bot = Mock()
        with patch.object(worker, "parent_input", return_value=io.BytesIO(b"STOP\n")):
            worker._start_stdin_stop_watcher(fake_bot)
            deadline = time.monotonic() + 2.0
            while not fake_bot.request_stop.called and time.monotonic() < deadline:
                time.sleep(0.01)
            fake_bot.request_stop.assert_called_once()


class OAuthAndAITimeoutTests(unittest.TestCase):
    def test_t01_t02_valid_token_is_not_rewritten_and_noninteractive_never_opens_browser(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / ".twitch_broadcaster_token.json"
            twitch_auth.save_tokens(path, {"access_token": "valid-tok", "refresh_token": "ref"})
            with (
                patch.object(
                    twitch_auth,
                    "validate",
                    return_value={"client_id": "cid", "login": "room", "scopes": ["channel:read:redemptions"], "expires_in": 3600},
                ),
                patch.object(twitch_auth, "save_tokens") as mock_save,
            ):
                tok = twitch_auth.get_access_token("cid", "room", path, twitch_auth.REDEMPTION_SCOPES)
                self.assertEqual(tok, "valid-tok")
                mock_save.assert_not_called()

            # Non-interactive call with invalid token must NOT invoke authorize_device.
            with (
                patch.object(twitch_auth, "validate", return_value=None),
                patch.object(twitch_auth, "authorize_device") as mock_auth,
            ):
                path.unlink()
                with self.assertRaises(twitch_auth.TemporaryTwitchError):
                    twitch_auth.get_access_token("cid", "room", path, twitch_auth.REDEMPTION_SCOPES, interactive=False)
                mock_auth.assert_not_called()

    def test_a01_slow_trickling_response_hits_wall_clock_deadline(self):
        class SlowResponse:
            def __init__(self):
                self._chunks = [b'{"choices":', b' [{"message":', b' {"content": "ok"}}]}']

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self, _n=-1):
                if not self._chunks:
                    return b""
                time.sleep(0.08)
                return self._chunks.pop(0)

        with (
            tempfile.TemporaryDirectory() as td,
            policy_scope(PolicyStore(Path(td))),
            patch("urllib.request.urlopen", return_value=SlowResponse()),
        ):
            with self.assertRaises(ai_client.TimeoutAIError):
                ai_client.request_completion(CFG, "primary", [{"role": "user", "content": "hi"}], timeout_seconds=0.12)


class ContextAutonomyAndImportTests(unittest.TestCase):
    def test_a06_login_only_profile_preserves_viewer_id_memory_notes(self):
        memory = {
            "streamer": {"facts": [], "jokes": []},
            "viewers": [dict(login="alice", user_id="42", facts=["MARKER_NOTE"], jokes=[], avoid=[])],
        }
        messages = [dict(author="alice", user_id="42", text="привет")]
        profiles = validate_profiles([dict(login="alice", prompt="simple")])
        rendered = str(_viewer_messages(messages, profiles, memory, "", target="alice"))
        self.assertIn("MARKER_NOTE", rendered)

    def test_a07_nonanswers_do_not_close_questions(self):
        question = dict(author="alice", time=100, text="Какой сегодня уровень?", message_id="m")
        for non_answer in ("Я тоже жду", "жиза", "плюсую", "кто бы знал", "подожду"):
            reply = dict(author="bob", time=101, text=non_answer, reply_parent_id="m")
            self.assertFalse(is_substantive_answer(question, reply), non_answer)
        real_reply = dict(author="bob", time=101, text="12 уровень", reply_parent_id="m")
        self.assertTrue(is_substantive_answer(question, real_reply))

    def test_a08_identical_question_from_two_viewers_counts_two_authors(self):
        buf = autonomous.ChatBuffer()
        cfg_auto = autonomous.AutoSettings(min_messages=1, min_authors=2)
        self.assertTrue(buf.add_irc("@id=m1;user-id=1 :alice!a@b PRIVMSG #room :Куда идти?", "room", "helper", 100, cfg_auto))
        self.assertFalse(buf.add_irc("@id=m2;user-id=2 :bob!a@b PRIVMSG #room :Куда идти?", "room", "helper", 101, cfg_auto))
        self.assertEqual(len(buf.messages), 1)
        self.assertEqual(buf.unique_authors(buf.messages), {"alice", "bob"})
        buf.moderate(ModerationEvent("user", user_id="2", login="bob"), 102)
        self.assertEqual(buf.unique_authors(buf.messages), {"alice"})

    def test_c07_c08_import_parses_false_strings_and_counts_all_skipped(self):
        rows = [
            dict(name=f"Card{i}", meaning="meaning", situations="here", enabled="false", allow_situational="false")
            for i in range(44)
        ]
        imported = parse_import_cards(json.dumps(rows))
        self.assertEqual(len(imported.cards), 40)
        self.assertFalse(imported.cards[0]["enabled"])
        self.assertFalse(imported.cards[0]["allow_situational"])
        self.assertEqual(imported.skipped, 4)

    def test_u06_int32_overflow_rejected_by_validators(self):
        with self.assertRaises(ValueError):
            autonomous.validate_settings({"hourly_limit": 2_147_483_648})
        with self.assertRaises(ValueError):
            local_context.validate_document({
                "version": 1,
                "settings": {"enabled": True, "global_pause_seconds": 0, "card_pause_seconds": 0,
                             "hourly_limit": 2_147_483_648, "max_per_reply": 1},
                "cards": [],
            })

    def test_m08_gitignore_ignores_autonomous_temp_files(self):
        repo_root = Path(__file__).resolve().parents[1]
        for name in (".autonomous.json.deadbeef.tmp", ".autonomous-quota.json.deadbeef.tmp"):
            proc = subprocess.run(["git", "check-ignore", "-q", name], cwd=repo_root)
            self.assertEqual(proc.returncode, 0, name)


@unittest.skipUnless(HAS_QT, "PySide6 is not installed")
class UIInspectorAndStartupRecoveryTests(unittest.TestCase):
    def test_u01_inspector_shows_confirmed_mode_while_worker_pending(self):
        app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            settings.save_settings(CFG, "original", root)
            with (
                patch.object(gui, "data_dir", return_value=root),
                patch.object(gui, "russian_question", return_value=QMessageBox.Discard),
            ):
                window = gui.MainWindow()
                window._active_values = window._saved_values.copy()
                window._runtime.auto_known = True
                window._runtime.auto_enabled = True
                window._runtime.auto_mode = "preview"
                window._set_running(True)
                window._dashboard_autonomy_mode("publish")
                text = window.inspector_values["autonomous"].text()
                self.assertIn("Предпросмотр", text)
                self.assertIn("ожидается применение", text)
                self.assertNotIn("Публикация в чат", text)
                window.close()
                app.processEvents()

    def test_u05_corrupt_utf8_env_or_prompt_opens_window_without_crashing(self):
        app = QApplication.instance() or QApplication([])
        for filename in (".env", "prompt.txt"):
            with self.subTest(filename=filename), tempfile.TemporaryDirectory() as td:
                root = Path(td)
                (root / filename).write_bytes(b"\xff")
                with (
                    patch.object(gui, "data_dir", return_value=root),
                    patch.object(gui, "russian_question", return_value=QMessageBox.Discard),
                ):
                    window = gui.MainWindow()
                    self.assertIn(filename, window.notice.text())
                    self.assertFalse(window.notice.isHidden())
                    self.assertEqual((root / filename).read_bytes(), b"\xff")
                    window.close()
                    app.processEvents()


if __name__ == "__main__":
    unittest.main()
