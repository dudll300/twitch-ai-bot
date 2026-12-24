"""Regression tests for v0.9.4 autonomous quality, selector diagnostics, TTL/quota and observability."""

import asyncio
import io
import json
from dataclasses import replace
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import ai_client
import autonomous as auto
from conversation_roles import ROLE_RULES, SourceRole
from conversation_scene import HELPLESS_DISCLAIMER, PERSONAL, build_scene, contradicts_scene, reconcile_plan
try:
    import history_gui
except ImportError:
    history_gui = None
from local_context import validate_document
from message_history import MessageHistory
import participation as part
from participation_gate import gate_candidates, message_kind
from safety import REASON_NAMES, SafetyReview
from safety_settings import policy_scope


CFG = {
    "TWITCH_CHANNEL": "chundon",
    "TWITCH_BOT_NAME": "chundobot",
    "AI_CHAT_URL": "https://provider.invalid/v1/chat/completions",
    "AI_API_KEY": "sk-test-secret-key-094",
    "AI_MODEL": "gpt-6.2-sol",
    "AI_PROMPT": "Ты Чунда — язвительная собеседница Twitch-чата стримерши Софи.",
}


def _msg(seq, author, text, *, t=1000.0, user_id="", message_id="", reply_parent_id=""):
    return {
        "sequence": seq,
        "author": author,
        "text": text,
        "time": t,
        "user_id": user_id or str(1000 + seq),
        "message_id": message_id or f"msg-{seq}",
        "reply_parent_id": reply_parent_id,
        "reply_parent_user_id": "",
        "reply_parent_login": "",
        "thread_id": "",
        "mentions": (),
    }


def _http_json(content):
    return io.BytesIO(json.dumps({"choices": [{"message": {"content": content}}]}).encode("utf-8"))


class QualityGuardRegressionTests(unittest.TestCase):
    def test_role_rules_require_direct_address_when_target_is_set(self):
        # Regression for #1894 (@chundon + 3rd person about Софи).
        self.assertIn("обращайся к нему напрямую", ROLE_RULES)
        self.assertIn("не говори о target в 3-м лице", ROLE_RULES)

    def test_personal_question_catches_slushala_in_past_tense(self):
        # Regression for #1976 ("Слушала такое в 16?").
        self.assertIsNotNone(PERSONAL.search("Слушала такое в 16?"))
        rows = [_msg(82, "poteryano", "Слушала такое в 16?")]
        plan = part.Plan(
            "reply", (82,), (82,), "poteryano", "answer", "ответить про музыку",
            source_roles=(SourceRole(82, "unknown"),), topic="музыкальный вкус в 16", version=2,
        )
        scene = build_scene(rows, plan.source_roles)
        reconciled = reconcile_plan(plan, scene, rows)
        self.assertEqual(reconciled.stance, "observer")
        self.assertIn("Не отвечай за адресата", reconciled.intent)

    def test_helpless_disclaimer_blocks_ne_znayu_vse_li_no_without_blocking_answers(self):
        # Regression for #1967 ("Не знаю, все ли нужны, но ...").
        bad = "Не знаю, все ли нужны, но «Удивительные и Наливные» звучит как бригада."
        self.assertIsNotNone(HELPLESS_DISCLAIMER.search(bad))
        rows = [_msg(30, "ulyashkina", "так. Удивительные и Наливные мне пока все выкапывать?")]
        plan = part.Plan(
            "reply", (30,), (30,), "ulyashkina", "reaction", "ответить",
            source_roles=(SourceRole(30, "unknown"),), topic="Удивительные и Наливные", version=2,
        )
        scene = build_scene(rows, plan.source_roles)
        self.assertTrue(contradicts_scene(bad, plan, scene, rows))
        good = "Обычно редкие сорта выгоднее оставлять до заказа, чтобы не терять бонус."
        self.assertFalse(contradicts_scene(good, plan, scene, rows))

    def test_wellbeing_catches_kak_pozhivaete_and_respects_greeting_gate(self):
        # Regression for #1960 ("как поживаете ?").
        for text in ("как поживаете ?", "как поживаешь?", "Как настроение?", "как делишки"):
            self.assertEqual(message_kind(text), "wellbeing", text)
        self.assertEqual(message_kind("добри утра!"), "greeting")
        rows = [_msg(3, "nikaame", "как поживаете ?")]
        hints = (SourceRole(3, "unknown"),)
        blocked = gate_candidates(rows, {3}, hints, greeting_ready=False)
        self.assertEqual(blocked.candidate_ids, frozenset())
        allowed = gate_candidates(rows, {3}, hints, greeting_ready=True)
        self.assertEqual(allowed.candidate_ids, frozenset({3}))
        self.assertEqual(allowed.greeting_ids, frozenset({3}))

    def test_style_hints_catch_new_v093_cliches_without_leaking_text(self):
        replies = [
            {"text": "@miklemukle Главное — не проснуться с подозрением SECRET_1"},
            {"text": "@ulyashkina Судя по этому «ОГО», выход как у босса SECRET_2"},
            {"text": "@reamwraith Ага, дядя внушительный SECRET_3"},
            {"text": "@nyoji Яма плюс росток — уже мини-босс SECRET_4"},
            {"text": "@miklemukle Вот так и начинается дискотека: сначала танцы, а потом стул SECRET_5"},
        ]
        hints = part._style_hints(replies)
        for label in ("Главное — …", "Судя по…", "Ага,…", "— уже…", "Вот так и начинается…", "Сначала …, а потом…"):
            self.assertIn(label, hints)
        self.assertNotIn("SECRET_", " ".join(hints))

    def test_selector_rules_restore_positive_participation_and_chain_first_order(self):
        rows = [_msg(10, "alice", "Сходил в шарагу впервые за два месяца и заболел", t=1000.0)]
        plan = {
            "version": 2, "action": "silent", "reason": "no_reason",
        }
        captured = []
        def fake_complete(cfg, model, messages, **kwargs):
            captured.append(messages)
            return json.dumps(plan)
        with patch("participation.request_completion", side_effect=fake_complete):
            part.request_decision(CFG, rows, auto.AutoSettings(), new_ids={10})
        rules = " ".join(m["content"] for m in captured[0] if m["role"] == "system")
        self.assertIn("событие, эмоция, история", rules)
        self.assertIn("выбирай reply, не отмалчивайся без причины", rules)
        self.assertIn("не переноси факты из невыбранных сообщений", rules)
        self.assertLess(rules.index("Сначала найди начало мысли"), rules.index("Для одной самодостаточной мысли"))
        self.assertNotIn("личные диалоги двух зрителей", rules)


class SelectorDiagnosticsAndContextTests(unittest.TestCase):
    def test_compact_chat_context_exposes_numeric_parent_seq(self):
        rows = [
            _msg(10, "alice", "Юньго подарила унитаз", message_id="m-parent"),
            _msg(11, "bob", "Поставила рядом с первым", message_id="m-child", reply_parent_id="m-parent"),
        ]
        compact = part._chat_context(CFG, rows, compact=True)
        self.assertNotIn("parent_seq", compact[0])
        self.assertEqual(compact[1]["parent_seq"], 10)

    def test_selector_splits_link_and_id_errors_out_of_roles_catchall(self):
        rows = [
            _msg(1, "alice", "Первая реплика", t=1000.0),
            _msg(2, "bob", "Вторая реплика", t=1005.0),
        ]
        cases = [
            (
                {
                    "version": 2, "action": "reply", "conversation": [1, 99], "basis": [2],
                    "target": "bob", "reason": "reaction", "topic": "тема", "intent": "цель",
                },
                "autonomous_selection_schema_unknown_id",
            ),
            (
                {
                    "version": 2, "action": "reply", "conversation": [1], "basis": [2],
                    "target": "bob", "reason": "reaction", "topic": "тема", "intent": "цель",
                },
                "autonomous_selection_schema_basis_outside_conversation",
            ),
            (
                {
                    "version": 2, "action": "reply", "conversation": [1, 2], "basis": [2],
                    "target": "bob", "reason": "reaction", "topic": "тема", "intent": "цель",
                    "links": [{"source": 2, "target": 1, "kind": "continuation", "evidence": "Первая"}],
                },
                "autonomous_selection_schema_link_order",
            ),
            (
                {
                    "version": 2, "action": "reply", "conversation": [1, 2], "basis": [2],
                    "target": "bob", "reason": "reaction", "topic": "тема", "intent": "цель",
                    "links": [{"source": 1, "target": 2, "kind": "answer", "evidence": "Вторая"}],
                },
                "autonomous_selection_schema_link_answer_uncertain",
            ),
            (
                {
                    "version": 2, "action": "reply", "conversation": [1, 2], "basis": [2],
                    "target": "bob", "reason": "reaction", "topic": "тема", "intent": "цель",
                    "links": [{"source": 1, "target": 2, "kind": "cancels", "evidence": "Вторая"}],
                },
                "autonomous_selection_schema_link_cancellation_uncertain",
            ),
        ]
        for payload, expected_code in cases:
            with self.subTest(expected=expected_code):
                self.assertIn(expected_code, REASON_NAMES)
                trace = ai_client.RequestTrace()
                with patch("participation.request_completion", return_value=json.dumps(payload, ensure_ascii=False)):
                    with self.assertRaises(part.ParticipationError) as err:
                        part.request_decision(CFG, rows, auto.AutoSettings(), new_ids={2}, request_trace=trace)
                self.assertEqual(err.exception.code, expected_code)
                self.assertEqual(trace.metadata["plan_conversation"], len(payload["conversation"]))
                self.assertEqual(trace.metadata["plan_basis"], len(payload["basis"]))

    def test_disconnected_plan_records_component_count_and_local_card_telemetry(self):
        rows = [
            _msg(1, "alice", "Играем в Petit Planet сегодня", t=1000.0),
            _msg(2, "bob", "Посадки много весят", t=1005.0),
        ]
        snap = validate_document({
            "version": 1,
            "settings": {"enabled": True, "global_pause_seconds": 300, "card_pause_seconds": 1800,
                         "hourly_limit": 4, "max_per_reply": 1},
            "cards": [{
                "id": "petit_planet", "name": "Petit Planet", "aliases": ["петит планет"],
                "meaning": "Уютная игра про планету и посадки.", "situations": "", "avoid": "", "example": "",
                "enabled": True, "allow_situational": False,
            }],
        })
        payload = {
            "version": 2, "action": "reply", "conversation": [1, 2], "basis": [2],
            "target": "bob", "reason": "reaction", "topic": "посадки", "intent": "отреагировать",
        }
        trace = ai_client.RequestTrace()
        with patch("participation.request_completion", return_value=json.dumps(payload, ensure_ascii=False)):
            with self.assertRaises(part.ParticipationError) as err:
                part.request_decision(
                    CFG, rows, auto.AutoSettings(), new_ids={2}, request_trace=trace,
                    local_snapshot=snap, stream_category="Petit Planet",
                )
        self.assertEqual(err.exception.code, "autonomous_selection_schema_disconnected")
        self.assertEqual(trace.metadata["plan_components"], 2)
        self.assertEqual(trace.metadata["local_cards_enabled"], 1)
        self.assertEqual(trace.metadata["local_direct"], 1)

        with tempfile.TemporaryDirectory() as td:
            store = MessageHistory(Path(td))
            review = SafetyReview(
                "error", "", ("autonomous_selection_schema_disconnected", "disconnected_no_links"),
                stage="selector_response", http_attempts=(1, 0, 0), twitch_attempted=False,
                context_metadata=tuple(trace.metadata.items()) + (("ttl_limited", 1),),
            )
            store.safety_event("autonomous", review)
            saved = store.safety_recent(1)[0]
            meta = saved["context_metadata"]
            self.assertEqual(meta["plan_components"], 2)
            self.assertEqual(meta["local_cards_enabled"], 1)
            self.assertEqual(meta["local_direct"], 1)
            self.assertEqual(meta["ttl_limited"], 1)
            if history_gui is not None:
                rendered = history_gui.format_diagnostics([saved])
                self.assertIn("карточек включено: 1", rendered)
                self.assertIn("совпало карточек: 1", rendered)
                self.assertIn("таймаут ограничен TTL", rendered)
                self.assertIn("несвязных групп в плане: 2", rendered)


class BudgetQuotaAndTimeoutTests(unittest.TestCase):
    def test_ttl_limited_metadata_distinguishes_partial_ttl_cap_from_full_timeout(self):
        # Regression for #1885 (remaining=17.26s < 20s transport cap).
        trace_limited = ai_client.RequestTrace()
        with patch("urllib.request.urlopen", side_effect=TimeoutError("PRIVATE")):
            with self.assertRaises(ai_client.TimeoutAIError):
                ai_client.request_completion(
                    CFG, "gpt-6.2-sol", [], request_stage="generator", trace=trace_limited,
                    before_request=lambda: 17.26, timeout_seconds=20,
                )
        self.assertEqual(trace_limited.metadata["ttl_limited"], 1)
        self.assertEqual(trace_limited.diagnostics, ["timeout_upstream"])

        trace_full = ai_client.RequestTrace()
        with patch("urllib.request.urlopen", side_effect=TimeoutError("PRIVATE")):
            with self.assertRaises(ai_client.TimeoutAIError):
                ai_client.request_completion(
                    CFG, "gpt-6.2-sol", [], request_stage="generator", trace=trace_full,
                    before_request=lambda: 25.0, timeout_seconds=20,
                )
        self.assertEqual(trace_full.metadata["ttl_limited"], 0)

    def test_generator_reserves_review_budget_and_review_floor_skips_doomed_call(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            now = [10000.0]
            auto.save_settings(root / "autonomous.json", auto.AutoSettings(enabled=True, reply_ttl_seconds=30))
            ctrl = auto.Autonomous(CFG, root, clock=lambda: now[0], monotonic_clock=lambda: now[0], emit=lambda *a, **k: None)
            ctrl.connect(None, lambda: False)
            for idx in range(3):
                ctrl.receive(f":viewer{idx}!u@h PRIVMSG #chundon :Реплика номер {idx}")
            now[0] += 3.0
            window = auto.RequestWindow(now[0] + 22.0, now[0] + 22.0)
            gen_trace = ai_client.RequestTrace(stage="generator_request")
            with policy_scope(ctrl.safety_store):
                timeout = ctrl.before_request(ctrl.generation, auto.Event(), window, request_trace=gen_trace)
            # 22s left on 30s TTL -> reserves 5s for review, giving generator 17s.
            self.assertAlmostEqual(timeout, 17.0, places=2)

            # Only 2s left before review (#1939) -> cancelled before spending HTTP!
            tight_window = auto.RequestWindow(now[0] + 2.0, now[0] + 2.0)
            rev_trace = ai_client.RequestTrace(stage="review_request")
            with policy_scope(ctrl.safety_store):
                with self.assertRaises(part.RequestCancelled) as err:
                    ctrl.before_request(ctrl.generation, auto.Event(), tight_window, request_trace=rev_trace)
            self.assertEqual(err.exception.code, "ttl_expired")

    def test_full_cycle_quota_gate_avoids_doomed_selector_when_two_slots_remain(self):
        # Regression for #1947/#1950/#1951 (selector spent last slot, generator got quota_exhausted).
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            now = [10000.0]
            auto.save_settings(root / "autonomous.json", auto.AutoSettings(enabled=True, request_hourly_limit=40))
            ctrl = auto.Autonomous(CFG, root, clock=lambda: now[0], monotonic_clock=lambda: now[0], emit=lambda *a, **k: None)
            ctrl.connect(None, lambda: False)
            for idx in range(3):
                ctrl.receive(f":viewer{idx}!u@h PRIVMSG #chundon :Сообщение {idx}")
            now[0] += 3.0
            # 38 recent calls -> only 2 slots available in the next 30s (< 3 needed for cycle).
            ctrl.requests = [now[0] - 10.0] * 38
            self.assertEqual(ctrl.wait_reason(), "quota_exhausted")
            self.assertFalse(ctrl.eligible())

            # If 1 old slot expires within reply_ttl_seconds (30s), 3 slots are available -> ready!
            ctrl.requests = [now[0] - 3590.0] + [now[0] - 10.0] * 37
            self.assertEqual(ctrl.wait_reason(), "ready")
            self.assertTrue(ctrl.eligible())

            # Small explicit limit (< 6) still allows starting (preserves small-limit behavior).
            auto.save_settings(root / "autonomous.json", auto.AutoSettings(enabled=True, request_hourly_limit=2))
            ctrl.refresh()
            ctrl.requests = []
            for idx in range(3):
                ctrl.receive(f":viewer{idx}!u@h PRIVMSG #chundon :Новое сообщение {idx}")
            now[0] += 3.0
            self.assertEqual(ctrl.wait_reason(), "ready")


if __name__ == "__main__":
    unittest.main()
