"""Unit tests for v0.9.3 features: AI card builder, import/export, live game category, review glossary & diagnostics."""

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from ai_client import RequestTrace
import autonomous as auto
from autonomous_context import capture_autonomous_context
from local_context import LocalCard, LocalSettings, LocalSnapshot, direct_bundle, prepare_context, validate_document
from local_context_builder import (
    export_cards_json,
    parse_generated_cards,
    parse_import_cards,
    prepare_card_generation,
)
from message_history import MessageHistory
from participation import Decision, PlanSchemaError, check_plan, parse_plan, request_decision
import rewards
from safety import SafetyReview
from testing import Credentials


CFG = {
    "TWITCH_CHANNEL": "streamer",
    "TWITCH_BOT_NAME": "mybot",
    "AI_BASE_URL": "https://api.example.com/v1",
    "AI_API_KEY": "sk-test-secret-key-12345",
    "AI_MODEL": "gpt-6.2-sol",
    "AI_PROMPT": "Ты дружелюбный бот канала.",
}


def _snapshot(cards, *, enabled=True):
    return validate_document(
        {
            "version": 1,
            "settings": {
                "enabled": enabled,
                "global_pause_seconds": 300,
                "card_pause_seconds": 1800,
                "hourly_limit": 4,
                "max_per_reply": 1,
            },
            "cards": cards,
        }
    )


class LocalContextBuilderTests(unittest.TestCase):
    def test_parse_generated_cards_filters_short_stopwords_and_collisions(self):
        existing = [
            {
                "id": "existing_1",
                "name": "Фанпей",
                "aliases": ["funpay"],
                "meaning": "Торговая площадка",
                "situations": "",
                "avoid": "",
                "example": "",
                "enabled": True,
                "allow_situational": False,
            }
        ]
        raw_ai = json.dumps(
            {
                "cards": [
                    {
                        "name": "Свага",
                        "aliases": ["сваги", "сваге", "ок", "ну", "стрим", "funpay", "свага", "svaga"],
                        "meaning": "Другой стример, знакомый канала.",
                        "avoid": "Не путать со стримером этого канала.",
                    },
                    {
                        "name": "Фанпей",
                        "aliases": ["фп"],
                        "meaning": "Дубликат существующей карточки.",
                    },
                    {
                        "name": "Прик",
                        "aliases": ["прикинь", "прик"],
                        "meaning": "Сокращение от слова «прикинь», а не имя человека.",
                    },
                ]
            },
            ensure_ascii=False,
        )
        result = parse_generated_cards(raw_ai, existing, api_key=CFG["AI_API_KEY"])
        self.assertEqual(len(result.cards), 2)
        svaga = result.cards[0]
        self.assertEqual(svaga["name"], "Свага")
        self.assertEqual(svaga["aliases"], ["сваги", "сваге", "svaga"])
        self.assertFalse(svaga["allow_situational"])
        self.assertTrue(svaga["enabled"])
        self.assertEqual(result.cards[1]["name"], "Прик")
        self.assertEqual(result.cards[1]["aliases"], ["прикинь"])
        self.assertEqual(result.skipped, 1)
        self.assertTrue(any("1–2" in w for w in result.warnings))
        self.assertTrue(any("стоп-слов" in w for w in result.warnings))
        self.assertTrue(any("пересекающихся" in w for w in result.warnings))

    def test_parse_generated_cards_rejects_leaked_secret(self):
        raw_ai = json.dumps({"cards": [{"name": "Тест", "meaning": CFG["AI_API_KEY"]}]})
        with self.assertRaises(ValueError):
            parse_generated_cards(raw_ai, (), api_key=CFG["AI_API_KEY"])

    def test_prepare_card_generation_rejects_secret_in_input(self):
        auth = Credentials(CFG["AI_BASE_URL"], CFG["AI_API_KEY"])
        with self.assertRaises(ValueError):
            prepare_card_generation(auth, CFG["AI_MODEL"], f"Свага {CFG['AI_API_KEY']}", ())

    def test_export_and_import_roundtrip_skips_duplicates(self):
        snap = _snapshot(
            [
                {
                    "id": "svaga",
                    "name": "Свага",
                    "aliases": ["сваги", "svaga"],
                    "meaning": "Другой стример.",
                    "situations": "",
                    "avoid": "",
                    "example": "",
                    "enabled": True,
                    "allow_situational": False,
                },
                {
                    "id": "prik",
                    "name": "Прик",
                    "aliases": ["прикинь"],
                    "meaning": "Сокращение от «прикинь».",
                    "situations": "",
                    "avoid": "",
                    "example": "",
                    "enabled": True,
                    "allow_situational": False,
                },
            ]
        )
        exported = export_cards_json(snap)
        # Import into dictionary that already has Свага.
        existing = [
            {
                "id": "svaga",
                "name": "Свага",
                "aliases": ["сваги"],
                "meaning": "Локальная версия стримера.",
                "situations": "",
                "avoid": "",
                "example": "",
                "enabled": True,
                "allow_situational": False,
            }
        ]
        imported = parse_import_cards(exported, existing)
        self.assertEqual(len(imported.cards), 1)
        self.assertEqual(imported.cards[0]["name"], "Прик")
        self.assertEqual(imported.skipped, 1)


class ReviewGlossaryAndCategoryTests(unittest.TestCase):
    def test_direct_cards_auto_activates_matching_active_game(self):
        snap = _snapshot(
            [
                {
                    "id": "ow2",
                    "name": "Overwatch 2",
                    "aliases": ["овервотч", "ow2"],
                    "meaning": "Командный шутер; фиолы = фиолетовый ранг, хг = хайграунд.",
                    "situations": "",
                    "avoid": "",
                    "example": "",
                    "enabled": True,
                    "allow_situational": False,
                }
            ]
        )
        # Chat mentions only game slang without repeating "Overwatch 2".
        without_game = direct_bundle(snap, "берём хг, иначе фиолы не апнем")
        self.assertEqual(without_game.direct, ())
        with_game = direct_bundle(snap, "берём хг, иначе фиолы не апнем", active_game="Overwatch 2")
        self.assertEqual([c.id for c in with_game.direct], ["ow2"])
        via_prepare = prepare_context(None, "берём хг", snapshot=snap, creative=False, active_game="overwatch 2")
        self.assertEqual([c.id for c in via_prepare.direct], ["ow2"])

    def test_capture_autonomous_context_includes_public_local_glossary_and_category(self):
        snap = _snapshot(
            [
                {
                    "id": "svaga",
                    "name": "Свага",
                    "aliases": ["сваги"],
                    "meaning": "Другой стример, друг канала.",
                    "situations": "",
                    "avoid": "Личный запрет не должен раздувать глоссарий.",
                    "example": "",
                    "enabled": True,
                    "allow_situational": False,
                }
            ]
        )
        bundle = direct_bundle(snap, "Прик у сваги онлайн вырос")
        messages = [
            {"sequence": 10, "author": "viewer1", "user_id": "111", "text": "Прик у сваги онлайн вырос", "time": 1700000000.0},
        ]
        decision = Decision("reply", "Ого, солидный рост у Сваги!", "viewer1", (10,), "reaction")
        ctx = capture_autonomous_context(
            CFG,
            decision,
            messages,
            {"conversation": messages, "participation_mode": "observer_reaction"},
            local_bundle=bundle,
            stream_category="Overwatch 2",
        )
        payload = json.loads(ctx.wire)
        self.assertEqual(payload["stream_category"], "Overwatch 2")
        self.assertEqual(
            payload["local_glossary"],
            [{"name": "Свага", "meaning": "Другой стример, друг канала."}],
        )

    def test_fetch_channel_info_extracts_clean_game_name(self):
        with patch.object(
            rewards,
            "api_json",
            return_value={"data": [{"broadcaster_id": "123", "game_id": "515025", "game_name": "Overwatch 2\n"}]},
        ) as api_mock:
            info = rewards.fetch_channel_info("cid", "tok", "123")
        api_mock.assert_called_once_with("/channels?broadcaster_id=123", "cid", "tok")
        self.assertEqual(info, {"game_name": "Overwatch 2", "game_id": "515025"})
        with self.assertRaises(ValueError):
            rewards.fetch_channel_info("cid", "tok", "bad-id")

    def test_autonomous_stream_category_ttl_and_privacy(self):
        now = [100.0]
        with tempfile.TemporaryDirectory() as directory:
            controller = auto.Autonomous(CFG, Path(directory), clock=lambda: 1700000000.0, monotonic_clock=lambda: now[0])
            controller.set_stream_category("Rob Ran")
            self.assertEqual(controller.current_stream_category(), "Rob Ran")
            now[0] += auto.STREAM_CATEGORY_TTL_SECONDS + 1
            self.assertEqual(controller.current_stream_category(), "")
            controller.set_stream_category("my email test@example.com")
            self.assertEqual(controller.current_stream_category(), "")


class SelectorDiagnosticsAndTelemetryTests(unittest.TestCase):
    def test_check_plan_records_disconnected_no_links_and_partial_links(self):
        messages = [
            {"sequence": 1, "author": "a", "text": "первая мысль", "time": 100.0, "message_id": "m1"},
            {"sequence": 2, "author": "b", "text": "вторая мысль", "time": 102.0, "message_id": "m2"},
            {"sequence": 3, "author": "c", "text": "третья мысль", "time": 104.0, "message_id": "m3", "reply_parent_id": "m2"},
        ]
        plan_no_links = parse_plan(
            json.dumps(
                {
                    "version": 2,
                    "action": "reply",
                    "conversation": [1, 2],
                    "basis": [2],
                    "target": "b",
                    "reason": "reaction",
                    "topic": "тема",
                    "intent": "ответить",
                }
            )
        )
        diag1 = []
        with self.assertRaises(PlanSchemaError) as ctx1:
            check_plan(plan_no_links, messages, {1, 2, 3}, diagnostics=diag1)
        self.assertEqual(ctx1.exception.category, "disconnected")
        self.assertIn("disconnected_no_links", diag1)

        plan_partial = parse_plan(
            json.dumps(
                {
                    "version": 2,
                    "action": "reply",
                    "conversation": [1, 2, 3],
                    "basis": [3],
                    "target": "c",
                    "reason": "reaction",
                    "topic": "тема",
                    "intent": "ответить",
                }
            )
        )
        diag2 = []
        with self.assertRaises(PlanSchemaError) as ctx2:
            check_plan(plan_partial, messages, {1, 2, 3}, diagnostics=diag2)
        self.assertEqual(ctx2.exception.category, "disconnected")
        self.assertIn("disconnected_partial_links", diag2)

    def test_request_decision_records_selector_model_and_injects_stream_category(self):
        snap = _snapshot(
            [
                {
                    "id": "robran",
                    "name": "Rob Ran",
                    "aliases": ["роб ран"],
                    "meaning": "Кооперативная игра про ограбления.",
                    "situations": "",
                    "avoid": "",
                    "example": "",
                    "enabled": True,
                    "allow_situational": False,
                }
            ]
        )
        messages = [
            {"sequence": 1, "author": "v1", "user_id": "10", "text": "лут сегодня лютый падает", "time": 1700000000.0},
            {"sequence": 2, "author": "v2", "user_id": "20", "text": "да, вынесли всё подчистую", "time": 1700000005.0},
        ]
        captured_calls = []

        def fake_complete(cfg, model, prompt, **kwargs):
            captured_calls.append((model, prompt))
            return json.dumps({"version": 2, "action": "silent", "reason": "no_reason"})

        trace = RequestTrace()
        settings = auto.AutoSettings(enabled=True, selector_model="gpt-6.2-sol-fast")
        with patch("participation.request_completion", side_effect=fake_complete):
            decision = request_decision(
                CFG,
                messages,
                settings,
                local_snapshot=snap,
                request_trace=trace,
                stream_category="Rob Ran",
            )
        self.assertEqual(decision.action, "silent")
        self.assertEqual(trace.metadata.get("selector_model"), "gpt-6.2-sol-fast")
        self.assertEqual(len(captured_calls), 1)
        model_used, prompt = captured_calls[0]
        self.assertEqual(model_used, "gpt-6.2-sol-fast")
        joined = "\n".join(m["content"] for m in prompt)
        self.assertIn("Rob Ran", joined)
        self.assertIn("Кооперативная игра про ограбления.", joined)

    def test_message_history_persists_redacted_selector_model(self):
        with tempfile.TemporaryDirectory() as directory:
            store = MessageHistory(Path(directory), secrets=(CFG["AI_API_KEY"],))
            review = SafetyReview(
                "local_allowed",
                "",
                ("disconnected_no_links",),
                stage="selector_request",
                context_metadata=(("selector_model", "gpt-6.2-sol"), ("candidates", 2)),
            )
            store.safety_event("autonomous", review)
            recent = store.safety_recent(5)
            self.assertEqual(len(recent), 1)
            self.assertEqual(recent[0]["context_metadata"]["selector_model"], "gpt-6.2-sol")
            self.assertEqual(recent[0]["reasons"], ("disconnected_no_links",))


if __name__ == "__main__":
    unittest.main()
