"""Public UI event contract, secret isolation and session-scoped history."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import io

from runtime_events import PREFIX, RuntimeState, UiEventEmitter, revision_id, install_ui_events, activation_url
from message_history import MessageHistory
from ui_state import load_ui_state, save_ui_state


class RuntimeTests(unittest.TestCase):
    def test_activation_links_reject_userinfo_and_nonstandard_ports(self):
        for value in ("https://@twitch.tv/activate", "https://:secret@twitch.tv/activate",
                      "https://twitch.tv:444/activate", "https://twitch.tv:bad/activate",
                      "https://twitch.tv.evil.example/activate", "http://twitch.tv/activate"):
            self.assertEqual(activation_url(value), "")
        self.assertEqual(activation_url("https://www.twitch.tv:443/activate"), "https://www.twitch.tv:443/activate")

    def test_behavior_save_is_independent_of_invalid_connection_data(self):
        from settings import save_settings
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / ".env"
            path.write_text('AI_BASE_URL="invalid-url"\n', encoding="utf-8")
            previous = path.read_bytes()
            save_settings({}, "Отвечай дружелюбно", root, sections=("behavior",), allow_incomplete=True)
            self.assertEqual(path.read_bytes(), previous)
            self.assertEqual((root / "prompt.txt").read_text(encoding="utf-8").strip(), "Отвечай дружелюбно")

    def test_live_connection_save_does_not_invalidate_running_tokens(self):
        from settings import save_settings
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            token = root / ".twitch_token.json"
            token.write_text("existing-token")
            save_settings({"TWITCH_BOT_NAME": "new_bot"}, "", root, sections=("connection",),
                          allow_incomplete=True, invalidate_auth=False)
            self.assertEqual(token.read_text(), "existing-token")

    def test_telemetry_does_not_interleave_the_quota_gate_and_http(self):
        from ai_client import request_completion
        order = []
        emitter = UiEventEmitter(write=lambda line: order.append("event"))
        def gate():
            order.append("gate")
            return 1
        def http(*args, **kwargs):
            order.append("http")
            return io.BytesIO(json.dumps({"choices": [{"message": {"content": "Готово"}}]}).encode())
        install_ui_events(emitter)
        try:
            with patch("urllib.request.urlopen", side_effect=http):
                request_completion({"AI_CHAT_URL": "https://provider.invalid/v1/chat/completions", "AI_API_KEY": "demo-key"},
                                   "demo/model", [{"role": "user", "content": "Привет"}], before_request=gate)
            self.assertEqual(order[order.index("gate") + 1], "http")
        finally:
            install_ui_events(None)

    def test_connection_readiness_is_independent_and_reconnect_clears_it(self):
        lines = []
        emitter = UiEventEmitter("session", lines.append)
        state = RuntimeState()
        emitter.emit("lifecycle", state="starting", channel="demo")
        emitter.emit("eventsub", state="ready")
        emitter.emit("chat", state="ready")
        emitter.emit("chat", state="disconnected")
        for line in lines[:2]:
            self.assertTrue(state.consume(line))
        self.assertEqual(state.chat, "unknown")
        self.assertEqual(state.ai, "unknown")
        self.assertTrue(state.consume(lines[2]))
        self.assertEqual(state.chat, "ready")
        self.assertTrue(state.consume(lines[3]))
        self.assertEqual(state.chat, "disconnected")

    def test_queue_counters_are_exact_and_duplicate_events_are_ignored(self):
        lines = []
        emitter = UiEventEmitter("session", lines.append)
        emitter.emit("lifecycle", state="starting")
        emitter.emit("queue", size=1, phase="queued")
        emitter.emit("queue", size=0, phase="started")
        emitter.emit("reply", state="sent", record_id="id")
        emitter.emit("queue", size=0, phase="finished")
        state = RuntimeState()
        for line in lines:
            state.consume(line)
        self.assertEqual((state.questions, state.answers, state.queue, state.processing), (1, 1, 0, False))
        self.assertFalse(state.consume(lines[3]))
        self.assertEqual(state.answers, 1)

    def test_malformed_and_old_session_events_do_not_replace_current_state(self):
        lines = []
        emitter = UiEventEmitter("current", lines.append)
        emitter.emit("lifecycle", state="starting")
        state = RuntimeState()
        state.consume(lines[0])
        for line in (PREFIX + "{}", PREFIX + "[]", PREFIX + "broken", lines[0].replace('"current"', '"old"'), lines[0].replace('"version": 1', '"version": 2')):
            self.assertFalse(state.consume(line))
        self.assertEqual(state.session, "current")

    def test_credentials_and_prompt_revisions_cannot_leak_in_events(self):
        lines = []
        emitter = UiEventEmitter("session", lines.append, secrets=("private-key",))
        emitter.emit("lifecycle", state="starting", model="private-key", api_key="private-key", prompt="Private instruction")
        emitter.emit("settings", section="autonomous", version="Private instruction")
        emitter.emit("auth", state="required", url="https://evil.example", device_code="private-device")
        text = "\n".join(lines)
        self.assertNotIn("private-key", text)
        self.assertNotIn("Private instruction", text)
        self.assertNotIn("private-device", text)
        self.assertNotIn("evil.example", text)
        event = json.loads(lines[1][len(PREFIX):])
        self.assertEqual(event["data"]["version"], revision_id("Private instruction"))

    def test_display_sink_failure_does_not_break_runtime(self):
        def broken(_):
            raise RuntimeError("display failed")
        UiEventEmitter(write=broken).emit("chat", state="ready")

    def test_history_filter_excludes_other_sessions(self):
        with tempfile.TemporaryDirectory() as directory:
            first, second = MessageHistory(directory), MessageHistory(directory)
            first.add("reward", "sent", answer="First")
            second.add("reward", "sent", answer="Second")
            rows = first.page(session=first.session)["rows"]
            self.assertEqual([row["answer"] for row in rows], ["First"])
            self.assertEqual(len(first.page()["rows"]), 2)

    def test_ui_preferences_are_allowlisted_and_corruption_is_recoverable(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            save_ui_state(root, {"theme": "light", "api_key": "private-key", "prompt": "private"})
            self.assertEqual(load_ui_state(root)["theme"], "light")
            self.assertNotIn("private", (root / "ui-state.json").read_text())
            (root / "ui-state.json").write_text("[]")
            self.assertEqual(load_ui_state(root)["theme"], "dark")

    def test_autonomous_telemetry_is_safe_typed_and_deduplicated(self):
        lines = []
        emitter = UiEventEmitter("session", lines.append, secrets=("secret-key",))
        emitter.emit("lifecycle", state="starting")
        emitter.emit("autonomous", enabled=True, mode="preview", requests_used=3, requests_limit=30,
                     replies_used=1, replies_limit=8, last_status="silent",
                     last_reason="no_reason", text="Private chat text", api_key="secret-key")
        emitter.emit("autonomous", enabled=True, mode="preview", requests_used=3, requests_limit=30,
                     replies_used=1, replies_limit=8, last_status="silent", last_reason="no_reason")
        self.assertEqual(len(lines), 2)
        self.assertNotIn("Private chat text", lines[1])
        self.assertNotIn("secret-key", lines[1])
        emitter.emit("autonomous", enabled=True, mode="publish", requests_used=4, requests_limit=30,
                     replies_used=2, replies_limit=8, last_status="error",
                     last_reason="Free form provider error text with secret-key")
        self.assertEqual(len(lines), 3)
        self.assertNotIn("Free form", lines[2])
        self.assertNotIn("secret-key", lines[2])
        state = RuntimeState()
        for line in lines:
            self.assertTrue(state.consume(line))
        self.assertTrue(state.auto_known)
        self.assertTrue(state.auto_enabled)
        self.assertEqual(state.auto_mode, "publish")
        self.assertEqual((state.auto_requests_used, state.auto_requests_limit), (4, 30))
        self.assertEqual((state.auto_replies_used, state.auto_replies_limit), (2, 8))
        self.assertEqual(state.auto_last_status, "error")
        self.assertEqual(state.auto_last_reason, "")
        # Strict type checks reject bool-as-int or negative counts.
        bad_bool = lines[2].replace('"requests_used": 4', '"requests_used": true').replace('"seq": 3', '"seq": 4')
        bad_neg = lines[2].replace('"requests_used": 4', '"requests_used": -1').replace('"seq": 3', '"seq": 5')
        self.assertFalse(state.consume(bad_bool))
        self.assertFalse(state.consume(bad_neg))

    def test_wait_reason_is_allowlisted_deduplicated_and_independent_of_last_decision(self):
        state, lines = RuntimeState(), []
        emitter = UiEventEmitter("session", lines.append, secrets=("private_key",))
        emitter.emit("lifecycle", state="starting")
        emitter.emit("autonomous", last_status="silent", last_reason="no_reason", wait_reason="pause")
        emitter.emit("autonomous", wait_reason="min_authors")
        emitter.emit("autonomous", wait_reason="min_authors")
        emitter.emit("autonomous", wait_reason="checking")
        self.assertEqual(len(lines), 4)
        for line in lines:
            self.assertTrue(state.consume(line))
        self.assertEqual((state.auto_wait_reason, state.auto_last_status, state.auto_last_reason),
                         ("checking", "silent", "no_reason"))
        for invalid in ("private_key", "provider_error", "private chat text", "pause\n", "a" * 49, 42):
            with self.subTest(invalid=invalid):
                emitter.emit("autonomous", wait_reason=invalid)
                self.assertNotIn("wait_reason", json.loads(lines[-1][len(PREFIX):])["data"])
                forged = json.loads(lines[3][len(PREFIX):])
                forged["seq"] = 10
                forged["data"]["wait_reason"] = invalid
                self.assertFalse(state.consume(PREFIX + json.dumps(forged)))
                self.assertEqual(state.auto_wait_reason, "checking")

    def test_autonomous_wait_reasons_follow_live_gates_without_changing_context(self):
        from autonomous import Autonomous, AutoSettings, save_settings
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            now, busy = 10000., False
            auto = Autonomous({"TWITCH_CHANNEL": "channel", "TWITCH_BOT_NAME": "helper"}, root,
                              clock=lambda: now, emit=lambda event: None)
            self.assertEqual(auto.wait_reason(), "disabled")
            path = root / "autonomous.json"
            path.write_text("invalid")
            auto.refresh()
            self.assertEqual(auto.wait_reason(), "settings_invalid")
            save_settings(path, AutoSettings(enabled=True))
            auto.refresh()
            self.assertEqual(auto.wait_reason(), "disconnected")
            auto.connect(None, lambda: busy)
            self.assertEqual(auto.wait_reason(), "no_messages")
            for index in range(3):
                auto.receive(f":viewer!u PRIVMSG #channel :Вопрос об игре {index}")
                self.assertEqual(auto.wait_reason(), "min_messages" if index < 2 else "min_authors")
            auto.receive(":other!u PRIVMSG #channel :Как пройти босса?")
            self.assertEqual(auto.wait_reason(), "settling")
            now += auto.settings.settle_seconds
            self.assertEqual(auto.wait_reason(), "ready")
            self.assertTrue(auto.eligible())
            auto.next_check = now + 5
            self.assertEqual(auto.wait_reason(), "waiting_next_check")
            auto.next_check = now
            auto.quota = [now]
            self.assertEqual(auto.wait_reason(), "pause")
            auto.quota *= auto.settings.hourly_limit
            self.assertEqual(auto.wait_reason(), "publication_quota_exhausted")
            auto.requests = [now] * auto.settings.request_hourly_limit
            self.assertEqual(auto.wait_reason(), "quota_exhausted")
            busy = True
            self.assertEqual(auto.wait_reason(), "paid_priority")
            busy, auto.quota_error = False, True
            self.assertEqual(auto.wait_reason(), "quota_storage_error")
            auto.quota_error = False
            now += 3600
            self.assertEqual(auto.wait_reason(), "no_messages")
            self.assertEqual((len(auto.buffer.messages), len(auto.quota), len(auto.requests)), (4, 8, 40))
            auto.disconnect()
            self.assertEqual(auto.wait_reason(), "disconnected")

    def test_autonomous_checking_event_stays_outside_real_http_reservation(self):
        import asyncio
        from autonomous import Autonomous, AutoSettings, save_settings
        from safety_settings import policy_scope
        from test_autonomous import FakeExecutor, line
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            save_settings(root / "autonomous.json", AutoSettings(enabled=True, settle_seconds=0))
            auto = Autonomous({"TWITCH_CHANNEL": "channel", "TWITCH_BOT_NAME": "helper"}, root,
                              clock=lambda: 10000., emit=lambda event: None)
            auto.executor = FakeExecutor()
            auto.connect(None, lambda: False)
            for index in range(3):
                auto.receive(line(f"viewer{index}", f"Вопрос об игре {index}"))
            lines = []
            install_ui_events(UiEventEmitter(write=lines.append))
            try:
                asyncio.run(auto.tick())
                self.assertEqual(auto.wait_reason(), "checking")
                self.assertEqual(json.loads(lines[-1][len(PREFIX):])["data"]["wait_reason"], "checking")
                with policy_scope(auto.safety_store, auto.pending.policy):
                    lines.clear()
                    auto.executor.kwargs[-1]["before_request"]()
                    self.assertEqual(lines, [])
                auto.emit_status()
                self.assertEqual(json.loads(lines[-1][len(PREFIX):])["data"]["requests_used"], 1)
            finally:
                install_ui_events(None)
                auto.close()

    def test_history_sessions_and_detail_safety_events_support_current_and_legacy_dbs(self):
        import sqlite3
        from safety import SafetyReview
        with tempfile.TemporaryDirectory() as directory:
            first = MessageHistory(directory, clock=lambda: 1000.0)
            rec1 = first.add("autonomous", "preview", viewer="alice", answer="Привет!")
            first.safety_event("preview", SafetyReview("allowed", "", ("creative_card",),
                stage="review_response", ai_attempted=True, model="demo/model", seconds=1.25,
                http_attempts=(1, 1, 1), twitch_attempted=False,
                context_metadata=(("selector_ms", 420), ("generator_ms", 610), ("creative_used", 1))),
                record_id=rec1)
            second = MessageHistory(directory, clock=lambda: 2000.0)
            rec2 = second.add("reward", "sent", viewer="bob", question="Как дела?", answer="Отлично!", sent_text="@bob Отлично!")
            sessions = second.sessions()
            self.assertEqual([item["session"] for item in sessions], [second.session, first.session])
            self.assertTrue(all(item["version"] for item in sessions))
            self.assertEqual([item["count"] for item in sessions], [1, 1])
            detail1 = second.detail(rec1)
            self.assertEqual(len(detail1["safety_events"]), 1)
            ev = detail1["safety_events"][0]
            self.assertEqual(ev["http_attempts"], (1, 1, 1))
            self.assertFalse(ev["twitch_attempted"])
            self.assertEqual(ev["context_metadata"]["selector_ms"], 420)
            self.assertEqual(second.detail(rec2)["safety_events"], [])

        # Legacy DB without sessions or safety_events tables still reads cleanly.
        with tempfile.TemporaryDirectory() as directory:
            db = Path(directory) / "message-history.sqlite3"
            conn = sqlite3.connect(db)
            conn.executescript("""
                CREATE TABLE records (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT NOT NULL UNIQUE,
                    session TEXT NOT NULL, created REAL NOT NULL, updated REAL NOT NULL,
                    kind TEXT NOT NULL, status TEXT NOT NULL,
                    channel TEXT NOT NULL DEFAULT '', viewer TEXT NOT NULL DEFAULT '',
                    viewer_id TEXT NOT NULL DEFAULT '', model TEXT NOT NULL DEFAULT '',
                    action TEXT NOT NULL DEFAULT '', reason TEXT NOT NULL DEFAULT '',
                    question TEXT NOT NULL DEFAULT '', answer TEXT NOT NULL DEFAULT '',
                    sent_text TEXT NOT NULL DEFAULT '', mode TEXT NOT NULL DEFAULT '',
                    context TEXT, search TEXT NOT NULL DEFAULT ''
                );
                CREATE TABLE events (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT, record_id TEXT NOT NULL,
                    time REAL NOT NULL, status TEXT NOT NULL, note TEXT NOT NULL DEFAULT ''
                );
            """)
            conn.execute("INSERT INTO records(id,session,created,updated,kind,status,answer,search) VALUES ('r1','old-sess',500.0,500.0,'reward','sent','Hi','hi')")
            conn.commit()
            conn.close()
            store = MessageHistory(directory)
            sessions = store.sessions()
            self.assertEqual(len(sessions), 1)
            self.assertEqual((sessions[0]["session"], sessions[0]["version"], sessions[0]["count"]), ("old-sess", "", 1))
            detail = store.detail("r1")
            self.assertEqual(detail["safety_events"], [])

    def test_autonomous_refresh_safety_and_emit_status(self):
        from autonomous import Autonomous
        from safety_settings import PolicyStore, SafetySettings
        lines = []
        emitter = UiEventEmitter("sess", lines.append)
        install_ui_events(emitter)
        try:
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                emitter.emit("lifecycle", state="starting")
                auto = Autonomous({"TWITCH_CHANNEL": "demo", "AI_MODEL": "m"}, root)
                auto.emit_status()
                auto.refresh_safety()
                store = PolicyStore(root)
                applied = store.apply(SafetySettings(review_timeout_seconds=11))
                auto.refresh_safety()
                state = RuntimeState()
                for line in lines:
                    state.consume(line)
                self.assertEqual(state.settings.get("safety"), revision_id(applied.version))
                self.assertTrue(state.auto_known)
                self.assertEqual(state.auto_requests_limit, auto.settings.request_hourly_limit)
        finally:
            install_ui_events(None)

    def test_answers_caption_russian_pluralization(self):
        try:
            from studio_artwork import _answers_caption
        except ImportError:
            self.skipTest("PySide6 unavailable in this Python environment")
        cases = {
            0: "ответов за эфир", 1: "ответ за эфир", 2: "ответа за эфир",
            4: "ответа за эфир", 5: "ответов за эфир", 11: "ответов за эфир",
            12: "ответов за эфир", 14: "ответов за эфир", 21: "ответ за эфир",
            22: "ответа за эфир", 25: "ответов за эфир", 111: "ответов за эфир",
            121: "ответ за эфир",
        }
        for count, expected in cases.items():
            self.assertEqual(_answers_caption(count), expected, count)


if __name__ == "__main__":
    unittest.main()
