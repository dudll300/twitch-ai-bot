"""SQLite history durability, refund audit, UUID preservation, recent context, profiles and memory."""

from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest

import memory
from irc import ModerationEvent
from message_history import HistoryReadError, MessageHistory, REFUND_STATUSES
from participation import _viewer_messages
from privacy import HIDDEN_DATA
from profiles import load_profiles, profile_for, reward_is_blocked, save_profiles, validate_profiles
from recent_context import for_reward
from viewer_recognition import related_context


LUHN_UUID = "1b7300fe-ca06-4791-8916-073401166833"


class MessageHistoryDurabilityTests(unittest.TestCase):
    def test_empty_readonly_does_not_create_db_and_corrupt_db_not_overwritten(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            h = MessageHistory(root)
            self.assertEqual(h.page(), {"rows": [], "more": False})
            self.assertFalse(h.path.exists())
            h.path.write_bytes(b"not a sqlite file")
            with self.assertRaises(HistoryReadError):
                h.page()
            self.assertEqual(h.path.read_bytes(), b"not a sqlite file")

    def test_refund_check_deduplicates_retries_and_hides_delivered_rewards(self):
        with tempfile.TemporaryDirectory() as td:
            h = MessageHistory(Path(td), clock=lambda: 1000)
            for status in REFUND_STATUSES:
                h.add("reward", status, redemption_id=f"s-{status}")
            h.add("reward", "sent", redemption_id="s-sent")
            h.add("reward", "rejected", redemption_id="s-rejected")
            h.add("autonomous", "error")
            rows = h.page(status="refund_check")["rows"]
            self.assertCountEqual([r["redemption_id"] for r in rows], [f"s-{s}" for s in REFUND_STATUSES])

            # Two failed attempts for one redemption produce ONE refund_check row.
            first_fail = h.add("reward", "skipped", redemption_id="retry-fail")
            second_fail = h.add("reward", "error", redemption_id="retry-fail")
            fail_rows = [r for r in h.page(status="refund_check")["rows"] if r["redemption_id"] == "retry-fail"]
            self.assertEqual([r["id"] for r in fail_rows], [second_fail])
            self.assertFalse(h.detail(first_fail)["redemption_delivered"])

            # A retry that succeeded removes the redemption from refund_check and marks detail delivered.
            ok_skip = h.add("reward", "skipped", redemption_id="retry-ok")
            h.add("reward", "sent", redemption_id="retry-ok")
            self.assertEqual([r for r in h.page(status="refund_check")["rows"] if r["redemption_id"] == "retry-ok"], [])
            self.assertTrue(h.detail(ok_skip)["redemption_delivered"])

    def test_luhn_uuid_preserved_while_secrets_and_cards_redacted_and_legacy_masked_ignored(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            h = MessageHistory(root, secrets=("sk-secret-value",), clock=lambda: 1000)
            h.add(
                "reward", "generating", redemption_id=LUHN_UUID,
                question="Карта 4532-0151-1283-0366 и ключ sk-secret-value",
            )
            reopened = MessageHistory(root)
            self.assertIn(LUHN_UUID, reopened.recent_redemption_ids())
            row = reopened.page()["rows"][0]
            self.assertEqual(row["redemption_id"], LUHN_UUID)
            self.assertIn(HIDDEN_DATA, row["question"])
            self.assertNotIn("sk-secret-value", row["question"])

            # UUID in conversation.message_id survives redaction so CLEARMSG works after restart.
            h.add(
                "autonomous", "sent", channel="room", viewer="alice", viewer_id="42",
                sent_text="@alice hello",
                context={"conversation": [dict(sequence=1, author="alice", user_id="42", message_id=LUHN_UUID, text="hi")], "basis": [1]},
            )
            self.assertEqual(len(h.recent_public_replies("room", 1010)), 1)
            h.note_moderation("room", ModerationEvent("message", message_id=LUHN_UUID))
            self.assertTrue(h.flush_moderation())
            self.assertEqual(len(MessageHistory(root).recent_public_replies("room", 1010)), 0)

            # Legacy records whose message_id was masked in v0.9.3 are excluded from public context.
            h.add(
                "autonomous", "sent", channel="room", viewer="bob", viewer_id="43",
                sent_text="@bob legacy",
                context={"conversation": [dict(sequence=1, author="bob", user_id="43", message_id=HIDDEN_DATA, text="old")], "basis": [1]},
            )
            self.assertEqual(h.recent_public_replies("room", 1010), [])

    def test_latest_sent_ordered_by_send_time_and_pagination_handles_russian_search(self):
        t = [1000.0]
        with tempfile.TemporaryDirectory() as td:
            h = MessageHistory(Path(td), clock=lambda: t[0])
            first = h.add("reward", "generating", question="Про босса")
            t[0] = 1005.0
            h.add("reward", "sent", question="Второй вопрос", sent_text="@a ок")
            t[0] = 1010.0
            h.update(first, "sent", sent_text="@a готово")
            self.assertEqual(h.page(session=h.session, status="sent", limit=1)["rows"][0]["id"], first)
            found = h.page(search="БОССА")["rows"]
            self.assertEqual([r["id"] for r in found], [first])

    def test_legacy_db_without_redemption_id_remains_readonly_until_write(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            h = MessageHistory(root, clock=lambda: 1000)
            rec = h.add("reward", "error", question="Старый вопрос")
            with closing(sqlite3.connect(h.path)) as conn:
                conn.execute("DROP INDEX IF EXISTS records_redemptions")
                conn.execute("ALTER TABLE records DROP COLUMN redemption_id")
            before = h.path.read_bytes()
            reopened = MessageHistory(root)
            self.assertEqual(reopened.page(status="refund_check")["rows"][0]["redemption_id"], "")
            self.assertEqual(reopened.recent_redemption_ids(), [])
            self.assertEqual(h.path.read_bytes(), before)
            reopened.update(rec, "cancelled", redemption_id="migrated-id")
            self.assertEqual(reopened.detail(rec)["redemption_id"], "migrated-id")


class RecentContextProfilesAndMemoryTests(unittest.TestCase):
    def test_recent_context_id_priority_rename_and_channel_isolation(self):
        with tempfile.TemporaryDirectory() as td:
            h = MessageHistory(Path(td), clock=lambda: 1000.0)
            h.add(
                "autonomous", "sent", channel="room", viewer="oldlogin", viewer_id="42",
                sent_text="@oldlogin Помню твой билд",
                context={"basis": [1], "conversation": [dict(sequence=1, author="oldlogin", user_id="42", text="Мой билд")]},
            )
            h.add(
                "autonomous", "sent", channel="other_room", viewer="oldlogin", viewer_id="42",
                sent_text="@oldlogin Чужой канал",
                context={"basis": [1], "conversation": [dict(sequence=1, author="oldlogin", user_id="42", text="Другой")]},
            )
            h.add(
                "autonomous", "preview", channel="room", viewer="oldlogin", viewer_id="42",
                mode="preview", sent_text="@oldlogin Превью",
                context={"basis": [1], "conversation": [dict(sequence=1, author="oldlogin", user_id="42", text="Превью")]},
            )
            # Same Twitch ID after login rename gets only room's published reply.
            ctx = for_reward(h, (), "room", "newlogin", "42", 1100.0, question="Привет")
            self.assertEqual(len(ctx), 1)
            self.assertIn("Помню твой билд", ctx[0]["text"])
            # Different Twitch ID with old login cannot steal context.
            self.assertEqual(for_reward(h, (), "room", "oldlogin", "999", 1100.0, question="Привет"), ())

    def test_profiles_id_priority_ban_and_corrupt_file_protection(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "profiles.json"
            rows = validate_profiles([
                dict(login="oldname", user_id="42", prompt="Личное", aliases=["Алиса"], enabled=True, reward_blocked=True),
            ])
            save_profiles(path, rows)
            loaded = load_profiles(path)
            # ID survives rename; recycled login with different ID does not match or get banned.
            self.assertIsNotNone(profile_for(loaded, "renamed", "42"))
            self.assertTrue(reward_is_blocked(loaded, "renamed", "42"))
            self.assertIsNone(profile_for(loaded, "oldname", "999"))
            self.assertFalse(reward_is_blocked(loaded, "oldname", "999"))
            # Corrupt profiles.json raises and is not cleared.
            path.write_text("{broken", encoding="utf-8")
            with self.assertRaises(Exception):
                load_profiles(path)
            self.assertEqual(path.read_text(encoding="utf-8"), "{broken")

    def test_login_only_profile_preserves_viewer_id_memory_notes_without_mention_spoofing(self):
        mem = {
            "streamer": {"facts": [], "jokes": []},
            "viewers": [dict(login="alice", user_id="42", facts=["ID_NOTE_MARKER"], jokes=[], avoid=[])],
        }
        profiles = validate_profiles([dict(login="alice", prompt="Коротко")])
        # Verified participant with user_id=42 keeps ID-keyed notes even with login-only profile.
        rendered = str(_viewer_messages([dict(author="alice", user_id="42", text="привет")], profiles, mem, "", target="alice"))
        self.assertIn("ID_NOTE_MARKER", rendered)
        # Mere text mention by another viewer does NOT supply user_id=42 to spoof ID notes.
        mention_ctx = related_context(profiles, "Скажи alice привет", mem)
        self.assertNotIn("ID_NOTE_MARKER", mention_ctx.prompt)

    def test_profiles_context_stays_within_privacy_budget(self):
        profiles = validate_profiles([dict(login=f"user{i}", prompt="a" * 10000) for i in range(41)])
        result = related_context(profiles, " ".join(p["login"] for p in profiles))
        self.assertIn("a" * 10000, result.prompt)
        self.assertLess(len(result.prompt), 400000)


if __name__ == "__main__":
    unittest.main()
