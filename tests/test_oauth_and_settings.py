"""OAuth resilience, redirect security, settings durability, process output and startup UI recovery."""

from concurrent.futures import ThreadPoolExecutor
from email.message import Message
import http.client
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch
import urllib.error
import urllib.request

import ai_client
import autonomous
import configuration
import local_context
import process_output
import rewards
import runtime_events
import settings
import testing
import twitch_auth

HAS_QT = bool(importlib.util.find_spec("PySide6"))
VALID_IDENTITY = b'{"client_id":"client","login":"helper","scopes":["chat:read","chat:edit"]}'


class _RedirectResponse(io.BytesIO):
    def __init__(self, status, body=b"", location=""):
        super().__init__(body)
        self.status = self.code = status
        self.reason = "Found" if status == 302 else "OK"
        self.headers = Message()
        if location:
            self.headers["Location"] = location

    def info(self):
        return self.headers


class OAuthAndRedirectSecurityTests(unittest.TestCase):
    def _redirect_chain(self, invoke, *, source, destination, body):
        calls = []

        class Connection(http.client.HTTPConnection):
            sock = None
            debuglevel = 0

            def __init__(self, host, **options):
                self.host = host

            def set_debuglevel(self, value):
                pass

            def request(self, method, path, data=None, headers=None, **options):
                calls.append((self.host, method, {k.lower(): v for k, v in headers.items()}))

            def getresponse(self):
                return _RedirectResponse(302, location=destination) if len(calls) == 1 else _RedirectResponse(200, body)

            def close(self):
                pass

        with patch("http.client.HTTPSConnection", Connection), \
                patch("http.client.HTTPConnection", Connection), \
                patch.object(urllib.request.ProxyHandler, "proxy_open", return_value=None):
            result = invoke()
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0][0], source)
        self.assertIn("authorization", calls[0][2])
        return result, calls

    def test_cross_origin_and_downgrade_redirects_strip_auth_headers(self):
        cfg = dict(AI_CHAT_URL="https://provider.invalid/chat/completions", AI_API_KEY="synthetic-key")
        _, calls = self._redirect_chain(
            lambda: ai_client.request_completion(cfg, "chosen", [{"role": "user", "content": "Привет"}]),
            source="provider.invalid", destination="https://outside.invalid/target",
            body=json.dumps({"choices": [{"message": {"content": "Ответ"}}]}).encode(),
        )
        self.assertNotIn("authorization", calls[1][2])

        _, calls = self._redirect_chain(
            lambda: twitch_auth.validate("synthetic-token"),
            source="id.twitch.tv", destination="https://outside.invalid/target", body=VALID_IDENTITY,
        )
        self.assertNotIn("authorization", calls[1][2])

        _, calls = self._redirect_chain(
            lambda: twitch_auth.validate("synthetic-token"),
            source="id.twitch.tv", destination="http://id.twitch.tv/target", body=VALID_IDENTITY,
        )
        self.assertNotIn("authorization", calls[1][2])

        _, same_calls = self._redirect_chain(
            lambda: twitch_auth.validate("synthetic-token"),
            source="id.twitch.tv", destination="https://id.twitch.tv:443/canonical", body=VALID_IDENTITY,
        )
        self.assertEqual(same_calls[1][2]["authorization"], same_calls[0][2]["authorization"])

    def test_valid_token_not_rewritten_noninteractive_never_opens_browser_and_concurrent_refresh_runs_once(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / ".twitch_broadcaster_token.json"
            twitch_auth.save_tokens(path, {"access_token": "valid-tok", "refresh_token": "ref-1"})
            good_info = {"client_id": "cid", "login": "room", "scopes": ["channel:read:redemptions"], "expires_in": 3600}
            with patch.object(twitch_auth, "validate", return_value=good_info), \
                    patch.object(twitch_auth, "save_tokens") as mock_save:
                self.assertEqual(
                    twitch_auth.get_access_token("cid", "room", path, twitch_auth.REDEMPTION_SCOPES),
                    "valid-tok",
                )
                mock_save.assert_not_called()

            # Concurrent expiry triggers only ONE refresh and never opens browser.
            refreshes = 0
            lock = threading.Lock()

            def validate_fn(tok):
                if tok == "new-tok":
                    return good_info
                return None

            def post_form_fn(_ep, _data):
                nonlocal refreshes
                with lock:
                    refreshes += 1
                return {"access_token": "new-tok", "refresh_token": "ref-2"}

            with patch.object(twitch_auth, "validate", side_effect=validate_fn), \
                    patch.object(twitch_auth, "post_form", side_effect=post_form_fn), \
                    patch.object(twitch_auth, "authorize_device") as mock_auth:
                with ThreadPoolExecutor(max_workers=4) as pool:
                    results = list(pool.map(
                        lambda _: twitch_auth.get_access_token("cid", "room", path, twitch_auth.REDEMPTION_SCOPES, interactive=False),
                        range(4),
                    ))
                self.assertEqual(results, ["new-tok"] * 4)
                self.assertEqual(refreshes, 1)
                mock_auth.assert_not_called()

            # Non-interactive with missing token fails without opening browser.
            path.unlink()
            with patch.object(twitch_auth, "validate", return_value=None), \
                    patch.object(twitch_auth, "authorize_device") as mock_auth:
                with self.assertRaises(twitch_auth.TemporaryTwitchError):
                    twitch_auth.get_access_token("cid", "room", path, twitch_auth.REDEMPTION_SCOPES, interactive=False)
                mock_auth.assert_not_called()

    def test_wrong_account_rejected_and_corrupt_refresh_preserves_cache(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / ".twitch_token.json"
            twitch_auth.save_tokens(path, {"access_token": "old", "refresh_token": "ref"})
            before = path.read_bytes()
            with patch.object(twitch_auth, "validate", return_value=None), \
                    patch.object(twitch_auth, "post_form", side_effect=twitch_auth.TemporaryTwitchError("bad json")), \
                    patch.object(twitch_auth, "authorize_device") as mock_auth:
                with self.assertRaises(twitch_auth.TemporaryTwitchError):
                    twitch_auth.get_access_token("cid", "helper", path)
                mock_auth.assert_not_called()
            self.assertEqual(path.read_bytes(), before)

            wrong_info = {"client_id": "cid", "login": "intruder", "scopes": ["chat:read", "chat:edit"], "expires_in": 3600}
            with patch.object(twitch_auth, "validate", side_effect=[None, wrong_info]), \
                    patch.object(twitch_auth, "post_form", return_value={"access_token": "bad-tok", "refresh_token": "ref"}), \
                    patch.object(twitch_auth, "authorize_device", return_value={"access_token": "bad-tok", "refresh_token": "ref"}):
                with self.assertRaises(RuntimeError):
                    twitch_auth.get_access_token("cid", "helper", path)


class SettingsAndProcessOutputTests(unittest.TestCase):
    def test_origin_bound_key_token_invalidation_and_atomic_pair_rollback(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = dict(
                TWITCH_CHANNEL="room", TWITCH_BOT_NAME="helper", TWITCH_CLIENT_ID="cid",
                TWITCH_REWARD_TITLE="Ask", AI_BASE_URL="https://a.example/v1",
                AI_API_KEY="sk-origin-a", AI_MODEL="primary", AI_FALLBACK_MODELS="backup",
            )
            settings.save_settings(cfg, "base prompt", root)
            # Changing provider origin without a new key must fail rather than leak key A to origin B.
            with self.assertRaises(ValueError):
                settings.save_settings(dict(cfg, AI_BASE_URL="https://b.example/v1", AI_API_KEY=""), "base prompt", root)
            # Changing bot login invalidates only bot token, not broadcaster token.
            bot_tok = root / ".twitch_token.json"
            broadcaster_tok = root / ".twitch_broadcaster_token.json"
            bot_tok.write_text("{}", encoding="utf-8")
            broadcaster_tok.write_text("{}", encoding="utf-8")
            settings.save_settings(dict(cfg, TWITCH_BOT_NAME="helper2"), "base prompt", root)
            self.assertFalse(bot_tok.exists())
            self.assertTrue(broadcaster_tok.exists())
            # Pair rollback if prompt replace fails.
            env = root / ".env"
            prompt = root / "prompt.txt"
            env_before, prompt_before = env.read_bytes(), prompt.read_bytes()
            real_replace = settings.os.replace

            def fail_prompt(src, dst):
                if Path(dst) == prompt:
                    raise OSError("disk full")
                return real_replace(src, dst)

            with patch("settings.os.replace", side_effect=fail_prompt):
                with self.assertRaises(OSError):
                    settings.save_settings(dict(cfg, AI_MODEL="new-model"), "new prompt", root)
            self.assertEqual(env.read_bytes(), env_before)
            self.assertEqual(prompt.read_bytes(), prompt_before)

    def test_explicit_recovery_backs_up_corrupt_env_and_prompt(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / ".env").write_bytes(b"\xff")
            (root / "prompt.txt").write_bytes(b"\xfe")
            settings.save_settings({"AI_MODEL": "new"}, "", root, allow_incomplete=True,
                                   sections=("connection",), recover_unreadable=True)
            settings.save_settings({}, "replacement", root, sections=("behavior",), recover_unreadable=True)
            self.assertEqual((root / ".env.recovery.bak").read_bytes(), b"\xff")
            self.assertEqual((root / "prompt.txt.recovery.bak").read_bytes(), b"\xfe")
            self.assertEqual(configuration.read_config(root / ".env")["AI_MODEL"], "new")
            self.assertEqual((root / "prompt.txt").read_bytes(), b"replacement\n")

    def test_int32_overflow_rejected_and_gitignore_covers_temp_files(self):
        with self.assertRaises(ValueError):
            autonomous.validate_settings({"hourly_limit": 2_147_483_648})
        with self.assertRaises(ValueError):
            local_context.validate_document({
                "version": 1,
                "settings": {"enabled": True, "global_pause_seconds": 0, "card_pause_seconds": 0,
                             "hourly_limit": 2_147_483_648, "max_per_reply": 1},
                "cards": [],
            })
        repo_root = Path(__file__).resolve().parents[1]
        for name in (".autonomous.json.deadbeef.tmp", ".autonomous-quota.json.deadbeef.tmp"):
            proc = subprocess.run(["git", "check-ignore", "-q", name], cwd=repo_root)
            self.assertEqual(proc.returncode, 0, name)

    def test_device_code_never_written_to_archive_and_utf8_chunks_survive(self):
        archive = io.StringIO()
        pipe = io.BytesIO()
        out = process_output.SessionOutput(archive, pipe)
        with patch("sys.stdout", out):
            emitter = runtime_events.UiEventEmitter("sess1", secrets=("secret-api-key",))
            emitter.emit("auth", state="required", account="helper", role="bot",
                         url="https://www.twitch.tv/activate", code="CODE-999", expires_in=60)
        self.assertIn("CODE-999", pipe.getvalue().decode("utf-8"))
        self.assertNotIn("CODE-999", archive.getvalue())

        decoder = process_output.ProcessLines()
        for byte in "Привет 🌌\nхвост".encode("utf-8"):
            decoder.feed(bytes([byte]))
        decoder.feed(b"", final=True)
        self.assertEqual(list(decoder.lines), ["Привет 🌌", "хвост"])


@unittest.skipUnless(HAS_QT, "PySide6 is not installed")
class StartupRecoveryAndInspectorUITests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        import gui
        from PySide6.QtWidgets import QMessageBox
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self._windows = []
        self.patches = [
            patch.object(gui, "data_dir", return_value=self.root),
            patch.object(gui, "russian_question", return_value=QMessageBox.Discard),
        ]
        for p in self.patches:
            p.start()

    def _open_window(self):
        import gui
        window = gui.MainWindow()
        self._windows.append(window)
        return window

    def _close_window(self, window):
        if window in self._windows:
            self._windows.remove(window)
        window._set_running(False)
        window.close()

    def tearDown(self):
        for window in list(reversed(self._windows)):
            self._close_window(window)
        self.app.processEvents()
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()

    def test_corrupt_prompt_and_env_survive_open_and_start_without_overwriting(self):
        for filename in (".env", "prompt.txt"):
            p = self.root / filename
            p.write_bytes(b"\xff")
            window = self._open_window()
            self.assertFalse(window.notice.isHidden())
            self.assertFalse(window._save_all(for_start=True))
            self.assertEqual(p.read_bytes(), b"\xff")
            self._close_window(window)
            p.unlink()

    def test_inspector_and_dashboard_show_confirmed_worker_mode_while_pending(self):
        window = self._open_window()
        window._runtime.auto_known = True
        window._runtime.auto_enabled = True
        window._runtime.auto_mode = "publish"
        window._set_running(True)
        window._dashboard_autonomy_mode("off")
        self.assertIn("Публикация в чат", window.inspector_values["autonomous"].text())
        self.assertIn("ожидается применение", window.inspector_values["autonomous"].text())
        self.assertIn("Публикация в чат", window.dashboard.participation_title.text())
        self.assertIn("ожидается применение", window.dashboard.participation_title.text())

    def test_second_window_cannot_silently_overwrite_newer_prompt(self):
        first = self._open_window()
        other = self._open_window()
        first.prompt.setPlainText("first")
        self.assertTrue(first._save(only=1))
        other.prompt.setPlainText("stale window")
        self.assertFalse(other._save(only=1))
        self.assertEqual((self.root / "prompt.txt").read_bytes(), b"first\n")


if __name__ == "__main__":
    unittest.main()
