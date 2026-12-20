"""Regression tests for autonomous naturalness, gating and protocol bug fixes."""

import asyncio
from concurrent.futures import Future
from dataclasses import asdict, replace
import io
from itertools import combinations
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import autonomous as auto
from ai_client import RequestTrace, build_messages
from conversation_roles import SourceRole
from conversation_scene import SceneLink, build_scene
from memory import viewer_for
from message_history import MessageHistory
import participation as part
from participation_gate import gate_candidates, message_kind
from safety import CONTEXT_REVIEW_RULE, REASON_NAMES, SafetyReview, describe_review


def row(sequence, text, author="viewer", time=None, user_id="123", **metadata):
    return dict(sequence=sequence, text=text, author=author, user_id=user_id,
                time=100 + sequence if time is None else time, **metadata)


def response(value):
    return io.BytesIO(json.dumps({"choices": [{"message": {"content": json.dumps(value)}}]}).encode())


class EmoteAndFillerGateTests(unittest.TestCase):
    def test_twitch_emotes_greetings_and_fillers_are_classified_cleanly(self):
        cases = [
            ("првт!", "greeting"),
            ("chundoHI", "greeting"),
            ("хай chundoHI", "greeting"),
            ("Привет всем chundoLove", "greeting"),
            ("дарова", "greeting"),
            ("здарова!", "greeting"),
            ("HeyGuys", "greeting"),
            ("chundoCry", "acknowledgement"),
            ("d1tyalQuestion d1tyalQuestion", "acknowledgement"),
            ("KEKW LULW", "acknowledgement"),
            ("ахахахах", "acknowledgement"),
            ("Ааа пон", "acknowledgement"),
            ("жиза", "acknowledgement"),
            ("лол", "acknowledgement"),
            ("Привет лоптик", "content"),
            ("У тебя есть сегодня работа chundoQuestion", "content"),
            ("Хороших вам каточек, побегу уже спать ironmouseCHATSLEEP comfyKitty", "content"),
            ("Блин мне мама такую вкусную корбанару сделала ваще шик", "content"),
        ]
        for text, expected in cases:
            with self.subTest(text=text):
                self.assertEqual(message_kind(text), expected)

    def test_emote_greeting_respects_greeting_cooldown_and_observer_mode(self):
        cfg = {"AI_MODEL": "primary", "AI_API_KEY": "test-key", "AI_CHAT_URL": "https://example.test/v1/chat/completions",
               "TWITCH_CHANNEL": "host", "TWITCH_BOT_NAME": "helper", "AI_PROMPT": "Ты Чунда — собеседница."}
        rows = [row(1, "chundoHI", author="other", user_id="456"), row(2, "хай chundoHI")]
        with patch("ai_client.urllib.request.urlopen") as http:
            decision = part.request_decision(cfg, rows, auto.AutoSettings(), greeting_ready=False)
        self.assertEqual(decision.action, "silent")
        http.assert_not_called()

        plan = part.Plan("reply", (2,), (2,), "viewer", "reaction", "Коротко поздороваться",
                         (SourceRole(2, "unknown", subject="приветствие"),), "приветствие", 2, "observer", ())
        replies = iter((response(asdict(plan)), response({"text": "Привет!"})))
        calls = []
        def fake_http(request, timeout):
            calls.append(json.loads(request.data))
            return next(replies)
        with patch("ai_client.urllib.request.urlopen", side_effect=fake_http):
            decision = part.request_decision(cfg, rows, auto.AutoSettings(), greeting_ready=True)
        self.assertEqual(decision.action, "reply")
        self.assertEqual(json.loads(calls[1]["messages"][-1]["content"])["participation_mode"], "observer_greeting")

    def test_pure_emote_messages_do_not_trigger_selector_calls(self):
        rows = [row(1, "chundoCry"), row(2, "KEKW"), row(3, "ахахахах")]
        hints = [SourceRole(r["sequence"], "unknown") for r in rows]
        gate = gate_candidates(rows, {1, 2, 3}, hints, greeting_ready=True)
        self.assertEqual(gate.candidate_ids, frozenset())

    def test_direct_other_person_greetings_and_acks_skip_http_completely(self):
        rows = [
            row(1, "@host привет chundoHI"),
            row(2, "@other спасибо"),
            row(3, "@other KEKW"),
            row(4, "@helper привет"),
        ]
        hints = [
            SourceRole(1, "owner", "host"),
            SourceRole(2, "viewer", "other"),
            SourceRole(3, "viewer", "other"),
            SourceRole(4, "bot", "helper"),
        ]
        gate = gate_candidates(rows, {1, 2, 3, 4}, hints, greeting_ready=True)
        self.assertEqual(gate.candidate_ids, frozenset({4}))
        self.assertEqual(gate.direct_bot_ids, frozenset({4}))


class ProtocolAndSafetyBugFixTests(unittest.TestCase):
    cfg = {"AI_MODEL": "primary", "AI_API_KEY": "test-key", "AI_CHAT_URL": "https://example.test/v1/chat/completions",
           "TWITCH_CHANNEL": "host", "TWITCH_BOT_NAME": "helper", "AI_PROMPT": "Характер бота."}

    def test_v2_sparse_source_roles_omitting_user_id_do_not_crash_selector_content(self):
        rows = [
            row(1, "Как настроить билд?", author="asker", user_id="456", message_id="m1"),
            row(2, "@asker через крит и скорость", author="viewer", user_id="123",
                reply_parent_id="m1", reply_parent_login="asker", reply_parent_user_id="456"),
        ]
        sparse_plan = {
            "version": 2, "action": "reply", "conversation": [1, 2], "basis": [2],
            "target": "viewer", "reason": "reaction", "intent": "Поддержать совет по билду",
            "topic": "настройка билда через крит", "stance": "observer",
            "source_roles": [
                {"id": 1, "kind": "unknown", "subject": "вопрос про билд"},
                {"id": 2, "kind": "viewer", "subject": "совет про крит и скорость"},
            ],
            "links": [{"source": 1, "target": 2, "kind": "answer", "evidence": "через крит и скорость"}],
        }
        replies = iter((response(sparse_plan), response({"text": "Крит со скоростью обычно надёжный вариант."})))
        with patch("ai_client.urllib.request.urlopen", side_effect=lambda req, timeout: next(replies)):
            decision = part.request_decision(self.cfg, rows, auto.AutoSettings())
        self.assertEqual(decision.action, "reply")
        self.assertEqual(decision.target, "viewer")

    def test_compact_v2_silent_plan_is_accepted_and_invalid_rejected(self):
        plan = part.parse_plan('{"version": 2, "action": "silent", "reason": "insufficient_context"}')
        self.assertEqual((plan.action, plan.reason, plan.version), ("silent", "insufficient_context", 2))
        for bad in (
            '{"version": 3, "action": "silent", "reason": "no_reason"}',
            '{"version": 2, "action": "silent", "reason": "answer"}',
            '{"version": 2, "action": "silent", "reason": "no_reason", "extra": 1}',
        ):
            with self.subTest(bad=bad), self.assertRaises(part.PlanSchemaError):
                part.parse_plan(bad)

    def test_check_plan_uses_explicit_irc_reply_edge_for_connectivity(self):
        rows = [
            row(1, "Сколько стоит новый скин?", author="asker", user_id="456", message_id="q1"),
            row(2, "@asker 1900 монет", author="viewer", user_id="123", reply_parent_id="q1"),
        ]
        roles = (SourceRole(1, "unknown", subject="цена скина"),
                 SourceRole(2, "viewer", "asker", "456", "Twitch reply metadata", subject="цена 1900 монет"))
        plan = part.Plan("reply", (1, 2), (2,), "viewer", "reaction", "Прокомментировать цену",
                         roles, "цена нового скина", 2, "observer", ())
        part.check_plan(plan, rows, {2})

    def test_explicit_twitch_reply_supports_selector_answer_link(self):
        rows = [
            row(1, "Во сколько завтра стрим?", author="asker", user_id="456", message_id="q1"),
            row(2, "@asker в 19:00 по мск", author="viewer", user_id="123", reply_parent_id="q1"),
        ]
        scene = build_scene(rows, links=(SceneLink(1, 2, "answer", "в 19:00 по мск"),))
        self.assertEqual(scene["messages"][0]["question_state"], "answered")

    def test_schema_error_codes_are_preserved_in_reason_names_and_history(self):
        for code in (
            "autonomous_selection_schema_role_coverage",
            "autonomous_selection_schema_missing_field",
            "autonomous_selection_schema_silent_format",
            "autonomous_validation",
            "autonomous_send",
            "autonomous_timeout",
        ):
            self.assertIn(code, REASON_NAMES)
            self.assertNotIn("Общая категория проверки", describe_review(SafetyReview("error", "", (code,))))
        with tempfile.TemporaryDirectory() as temporary:
            store = MessageHistory(Path(temporary))
            store.safety_event("autonomous", SafetyReview("error", "", ("autonomous_selection_schema_role_coverage",)))
            recent = store.safety_recent()
            self.assertEqual(recent[0]["reasons"], ("autonomous_selection_schema_role_coverage",))

    def test_v2_errors_only_identify_local_fields_and_formats(self):
        reply = dict(version=2, action='reply', basis=[1], target='', topic='матч',
                     intent='поддержать', reason='reaction')
        for data, category, detail in (
                (dict(reply, basis='PRIVATE_VALUE'), 'wrong_type', 'schema_field_basis'),
                (dict(reply, links={}), 'wrong_type', 'schema_field_links'),
                (dict(reply, basis=[1, 2]), 'missing_field', 'schema_field_conversation'),
                (dict(reply, action='silent', reason='no_reason'), 'silent_format', 'schema_format_mix'),
                (dict(reply, reason='no_reason'), 'reply_format', 'schema_format_mix')):
            diagnostics = []
            with self.subTest(category=category, detail=detail):
                with self.assertRaisesRegex(part.PlanSchemaError, category):
                    part.parse_plan(json.dumps(data), diagnostics=diagnostics)
                self.assertIn(detail, diagnostics)
                self.assertTrue(set(diagnostics) <= REASON_NAMES.keys())
        diagnostics = []
        with self.assertRaises(part.PlanSchemaError):
            part.parse_plan(json.dumps(dict(reply, PRIVATE_FIELD='PRIVATE_VALUE')), diagnostics=diagnostics)
        self.assertNotIn('PRIVATE', str(diagnostics))

    def test_memory_viewer_for_is_case_insensitive_for_login(self):
        memory = {"streamer": {"facts": [], "jokes": []},
                  "viewers": [{"login": "lopotik", "user_id": "", "facts": ["Играет ночью"], "jokes": [], "avoid": []}]}
        self.assertIsNotNone(viewer_for(memory, "Lopotik", ""))


class NaturalFitTests(unittest.IsolatedAsyncioTestCase):
    cfg = {"AI_MODEL": "primary", "AI_API_KEY": "test-key", "AI_CHAT_URL": "https://example.test/v1/chat/completions",
           "TWITCH_CHANNEL": "host", "TWITCH_BOT_NAME": "helper", "AI_PROMPT": "Характер бота."}

    def test_selector_examples_parse_and_dependent_offer_includes_earlier_item(self):
        rows = [row(1, 'Хочу драконово дерево', author='other', user_id='789'),
                row(2, 'давай куплю шо хош')]
        plan = dict(version=2, action='reply', conversation=[1, 2], basis=[2], target='viewer',
                    topic='драконово дерево', reason='reaction', intent='поддержать предложение',
                    links=[dict(source=1, target=2, kind='continuation', evidence='давай куплю')])
        profiles = [dict(login='viewer', user_id='123', aliases=[], enabled=True, prompt='Называй меня мистер дудл')]
        with patch('participation.request_completion', side_effect=[json.dumps(plan),
                   json.dumps({'text': 'Щедрое предложение, мистер дудл!'})]) as api:
            result = part.request_decision(self.cfg, rows, auto.AutoSettings(), new_ids={2}, profiles=profiles)
        self.assertEqual(result.action, 'reply')
        selector, generator = [call.args[2] for call in api.call_args_list]
        rules = ' '.join(entry['content'] for entry in selector if entry['role'] == 'system')
        decoder = json.JSONDecoder()
        raw_examples = [decoder.raw_decode('{"version":2' + tail)[0] for tail in rules.split('{"version":2')[1:]]
        examples = [part.parse_plan(json.dumps(data)) for data in raw_examples]
        self.assertTrue(any(example.action == 'silent' for example in examples))
        self.assertTrue(any(len(example.conversation) == 1 for example in examples))
        self.assertTrue(any(len(example.conversation) > 1 and example.links and not example.source_roles
                            for example in examples))
        for data in raw_examples:
            if data['action'] == 'reply':
                self.assertIsInstance(data['conversation'], list)
        self.assertIn('silent/insufficient_context', rules)
        self.assertIn('признать незнание', rules)
        self.assertIn('просить уточнения', rules)
        data = json.loads(generator[-1]['content'])
        self.assertEqual([item['text'] for item in data['selected_conversation']], [r['text'] for r in rows])
        self.assertIn('Называй меня мистер дудл', str(generator))
        self.assertNotIn('прозвища и подколы из профиля зрителя необязательны', str(generator))
        instructions = ' '.join(item['content'] for item in generator[:-1])
        for example in ('сломал что-то', 'сломался', 'покупки'):
            self.assertIn(example, CONTEXT_REVIEW_RULE)
            self.assertNotIn(example, instructions)
        self.assertIn('topic', CONTEXT_REVIEW_RULE)
        self.assertIn('topic', instructions)
        self.assertIn('selected_conversation', instructions)

    def test_generator_sees_recent_replies_to_same_target_across_topics_without_leaking_others(self):
        rows = [row(10, "Интересно какие у кого итоги года на твиче будут", author="lopotik", user_id="77")]
        recent = [
            {"time": 10, "text": "@lopotik Прошлый подкол, извращюга.", "target": "lopotik", "source": "autonomous", "basis": (1,)},
            {"time": 20, "text": "@other Ответ другому зрителю.", "target": "other", "source": "autonomous", "basis": (2,)},
            {"time": 30, "text": "@lopotik Второй подкол, извращюга.", "target": "lopotik", "source": "autonomous", "basis": (3,)},
            {"time": 40, "text": "@lopotik Третий подкол, извращюга.", "target": "lopotik", "source": "autonomous", "basis": (4,)},
        ]
        plan = part.Plan("reply", (10,), (10,), "lopotik", "reaction", "Коротко отреагировать на итоги года")
        calls = []
        replies = iter((response(asdict(plan)), response({"text": "Итоги года всегда напоминают, сколько часов ушло на стримы."})))
        def fake_http(request, timeout):
            calls.append(json.loads(request.data))
            return next(replies)
        with patch("ai_client.urllib.request.urlopen", side_effect=fake_http):
            decision = part.request_decision(self.cfg, rows, auto.AutoSettings(), recent_replies=recent)
        self.assertEqual(decision.action, "reply")
        gen_payload = json.loads(calls[1]["messages"][-1]["content"])
        texts = [item["text"] for item in gen_payload["recent_bot_replies"]]
        self.assertEqual(len(texts), 2)
        self.assertIn("@lopotik Второй подкол, извращюга.", texts)
        self.assertIn("@lopotik Третий подкол, извращюга.", texts)
        self.assertNotIn("@other Ответ другому зрителю.", str(calls[1]))

    def test_still_relevant_cancels_answer_when_chat_answered_during_generation(self):
        settings = auto.AutoSettings()
        original = [row(1, "Когда вы успеваете вкачать фулл бп?", author="asker", user_id="1", time=100, message_id="q1")]
        answer_decision = part.Decision("reply", "На старте дают бонусные уровни.", "asker", (1,), "answer")
        reaction_decision = part.Decision("reply", "Боевой пропуск и правда длинный.", "asker", (1,), "reaction")

        explicit_later = original + [row(2, "@asker да там за задания быстро капает", author="helper_viewer",
                                         user_id="2", time=104, reply_parent_id="q1")]
        self.assertFalse(part.still_relevant(answer_decision, original, explicit_later, {1}, 106, settings))
        self.assertTrue(part.still_relevant(reaction_decision, original, explicit_later, {1}, 106, settings))

        uncertain_later = original + [row(2, "@asker не знаю, сам удивляюсь", author="helper_viewer",
                                          user_id="2", time=104, reply_parent_id="q1")]
        self.assertTrue(part.still_relevant(answer_decision, original, uncertain_later, {1}, 106, settings))

    def test_explicit_reactions_do_not_close_questions_at_any_stage(self):
        question = row(1, 'Во сколько стрим?', author='asker', message_id='root')
        decision = part.Decision('reply', 'Вечером после работы.', 'asker', (1,), 'answer')
        for text in ('KEKW', '🤣🤣🤣🤣', 'хахаха', 'мне тоже интересно', 'тоже хочу знать', '+1', 'спасибо!'):
            with self.subTest(text=text):
                rows = [question, row(2, '@asker ' + text, reply_parent_id='root')]
                self.assertEqual(build_scene(rows)['messages'][0]['question_state'], 'open')
                self.assertTrue(part.still_relevant(decision, [question], rows, {1}, 104, auto.AutoSettings()))
                with self.assertRaisesRegex(ValueError, 'scene_answer_uncertain'):
                    build_scene(rows, links=(SceneLink(1, 2, 'answer', text),))

    def test_helpless_disclaimer_on_streamer_question_is_blocked_but_general_help_stays(self):
        cases = [
            ("Ты будешь сегодня играть в Доту?", "Ну я вообще не знаю про это, но Дота всегда весело."),
            ("Почему ты не пикнула Мерси?", "Я не в курсе, спроси у стримера, но Мерси сейчас слабая."),
            ("Ты смотрела этот фильм?", "Я просто бот, но фильм вроде годный."),
            ("Софа, куда ты пошла?", "Я вообще не знаю, что она решила, но скоро вернётся."),
        ]
        for question, bad_reply in cases:
            with self.subTest(question=question):
                rows = [row(1, question)]
                plan = part.Plan("reply", (1,), (1,), "viewer", "reaction", "Ответить как наблюдатель")
                replies = iter((response(asdict(plan)), response({"text": bad_reply})))
                with patch("ai_client.urllib.request.urlopen", side_effect=lambda req, timeout: next(replies)):
                    decision = part.request_decision(self.cfg, rows, auto.AutoSettings())
                self.assertEqual(decision.action, "silent")

        # General chat question with concrete advice stays allowed.
        rows = [row(1, "У меня одного стрим пролагивает?")]
        plan = part.Plan("reply", (1,), (1,), "viewer", "answer", "Посоветовать перезагрузить плеер")
        replies = iter((response(asdict(plan)), response({"text": "Картинку я не вижу, попробуй перезагрузить плеер."})))
        with patch("ai_client.urllib.request.urlopen", side_effect=lambda req, timeout: next(replies)):
            decision = part.request_decision(self.cfg, rows, auto.AutoSettings())
        self.assertEqual(decision.action, "reply")

        # Natural '5 kopecks' chat-member side remark without helpless disclaimer stays allowed.
        rows = [row(1, "Ты будешь сегодня играть в Доту?")]
        plan = part.Plan("reply", (1,), (1,), "viewer", "reaction", "Короткие 5 копеек про Доту")
        replies = iter((response(asdict(plan)), response({"text": "Снова Дота? Похоже, сегодня без тильта не обойдётся."})))
        with patch("ai_client.urllib.request.urlopen", side_effect=lambda req, timeout: next(replies)):
            decision = part.request_decision(self.cfg, rows, auto.AutoSettings())
        self.assertEqual(decision.action, "reply")

    def test_explicit_owner_question_with_answer_reason_stops_before_generator(self):
        rows = [row(1, "@host во сколько завтра стрим?")]
        plan = part.Plan("reply", (1,), (1,), "viewer", "answer", "Ответить про расписание")
        with patch("ai_client.urllib.request.urlopen", return_value=response(asdict(plan))) as http:
            decision = part.request_decision(self.cfg, rows, auto.AutoSettings())
        self.assertEqual(decision.action, "silent")
        self.assertEqual(http.call_count, 1)

    def test_selector_payload_is_compact_and_static_rules_precede_dynamic_context(self):
        rows = [row(i, f"Сообщение в чате номер {i} про игру", author=f"u{i%4}", user_id=str(100 + i % 4),
                    message_id=f"m{i}") for i in range(1, 21)]
        profiles = [
            {"login": "u0", "user_id": "100", "aliases": [], "enabled": True, "prompt": "Стиль для u0"},
            {"login": "u1", "user_id": "101", "aliases": [], "enabled": True, "prompt": "Стиль для u1"},
        ]
        captured = []
        for idx, target in ((20, "u0"), (17, "u1")):
            plan = part.Plan("reply", (idx,), (idx,), target, "reaction", "Реакция")
            replies = iter((response(asdict(plan)), response({"text": "Хорошая мысль."})))
            calls = []
            def fake_http(request, timeout):
                calls.append(json.loads(request.data))
                return next(replies)
            with patch("ai_client.urllib.request.urlopen", side_effect=fake_http):
                part.request_decision(self.cfg, rows, auto.AutoSettings(), profiles=profiles)
            captured.append(calls)
        sel_user = json.loads(captured[0][0]["messages"][-1]["content"])
        self.assertNotIn("source_recipient_hints", sel_user)
        self.assertNotIn("message_authors", sel_user["identities"])
        self.assertNotIn("evidence", sel_user["conversation_scene"]["messages"][0].get("statement", {}))
        self.assertLess(len(captured[0][0]["messages"][-1]["content"]), 6500)
        # First 4 static generator system messages are identical across different viewers (prompt caching).
        gen_a = [m["content"] for m in captured[0][1]["messages"][:4]]
        gen_b = [m["content"] for m in captured[1][1]["messages"][:4]]
        self.assertEqual(gen_a, gen_b)
        self.assertNotIn("Стиль для u0", str(gen_a))

    def test_compact_selector_http_and_target(self):
        data = dict(version=2, action='reply', basis=[1], target=' @Viewer ', reason='reaction',
                    topic='победа', intent='поздравить')
        rows = [row(1, 'Наконец победил босса!')]
        trace = RequestTrace()
        raw = '```json\n' + json.dumps(data) + '\n```'
        first = io.BytesIO(json.dumps({'choices': [{'message': {'content': raw}}]}).encode())
        with patch('urllib.request.urlopen', side_effect=[first, response({'text': 'Заслуженная победа!'})]) as calls:
            result = part.request_decision(self.cfg, rows, auto.AutoSettings(), request_trace=trace)
        self.assertEqual((result.target, result.basis, calls.call_count), ('viewer', (1,), 2))
        selector = json.loads(calls.call_args_list[0].args[0].data)['messages']
        rules = ' '.join(item['content'] for item in selector if item['role'] == 'system')
        self.assertIn('"target":"viewer"', rules)
        self.assertNotIn('"target":"@viewer"', rules)
        self.assertTrue({'compact_single', 'normalized_target', 'unwrapped_json'} <= set(trace.diagnostics))
        diagnostics = []
        untargeted = part.parse_plan(json.dumps(dict(data, target=None)), diagnostics=diagnostics)
        self.assertEqual(untargeted.target, '')
        self.assertIn('normalized_target', diagnostics)
        for target in (False, 0, [], '@', ' ', '@@viewer', 'someone'):
            with self.subTest(target=target), self.assertRaises(ValueError):
                part.check_plan(part.parse_plan(json.dumps(dict(data, target=target))), rows, {1})
        for invalid in ('comment ' + raw, raw + ' text', json.dumps(dict(data, basis=[1, 2])),
                        '{"action":"silent","action":"silent","reason":"no_reason"}'):
            with self.assertRaises(ValueError):
                part.parse_plan(invalid)

    def test_v2_default_fields_are_independently_optional(self):
        reply = dict(version=2, action='reply', reason='reaction', basis=[1], target='viewer',
                     topic='матч', intent='поздравить')
        silent = dict(version=2, action='silent', reason='no_reason')
        for base, defaults in (
            (reply, dict(conversation=[1], stance='observer', links=[], source_roles=[])),
            (silent, dict(conversation=[], basis=[], stance='observer', links=[], source_roles=[],
                          target='', intent='', topic='')),
        ):
            expected = part.parse_plan(json.dumps(dict(base, **defaults)))
            for size in range(len(defaults) + 1):
                for subset in combinations(defaults.items(), size):
                    with self.subTest(fields=subset):
                        self.assertEqual(part.parse_plan(json.dumps(dict(base, **dict(subset)))), expected)

    def test_normalization_keeps_id_and_graph_checks(self):
        data = dict(version=2, action='reply', reason='reaction', basis=2, target=None,
                    topic='матч', intent='поздравить')
        diagnostics = []
        plan = part.parse_plan(json.dumps(data), diagnostics=diagnostics)
        self.assertEqual((plan.basis, plan.conversation, plan.target), ((2,), (2,), ''))
        self.assertIn('normalized_basis', diagnostics)
        rows = [row(1, 'Новый матч', message_id='m'), row(2, 'Победили!', reply_parent_id='m')]
        part.check_plan(plan, rows, {2})
        with self.assertRaises(part.RequestCancelled):
            part.check_plan(plan, rows, {2}, {2})
        with self.assertRaisesRegex(part.PlanSchemaError, 'no_fresh_basis'):
            part.check_plan(plan, rows, {1})
        for basis in (True, 0, -1, 2.0, '2', [2, 2], [1, 2], [None]):
            with self.subTest(basis=basis), self.assertRaises(part.PlanSchemaError):
                part.parse_plan(json.dumps(dict(data, basis=basis)))
        for change in (dict(basis=3), dict(conversation=[1, 3]), dict(conversation=[1, 2],
                       links=[dict(source=1, target=2, kind='continuation', evidence='выдумка')])):
            with self.subTest(change=change), self.assertRaises(ValueError):
                part.check_plan(part.parse_plan(json.dumps(dict(data, **change))), rows, {2})
        chain = part.parse_plan(json.dumps(dict(data, basis=[1, 2], conversation=[1, 2])))
        part.check_plan(chain, rows, {2})
        with self.assertRaisesRegex(part.PlanSchemaError, 'mixed_threads'):
            part.check_plan(chain, [dict(rows[0], thread_id='left'), dict(rows[1], thread_id='right')], {2})
        with self.assertRaisesRegex(part.PlanSchemaError, 'disconnected'):
            part.check_plan(chain, [rows[0], row(2, 'Победили!')], {2})

    def test_missing_roles_need_structural_links(self):
        data = dict(version=2, action='reply', basis=[2], conversation=[1, 2], target='', reason='reaction',
                    topic='победа', intent='поздравить', links=[], stance='observer')
        rows = [row(1, 'Босс повержен!', message_id='first'), row(2, 'После ста попыток!')]
        plan = part.parse_plan(json.dumps(data))
        with self.assertRaisesRegex(ValueError, 'disconnected'):
            part.check_plan(plan, rows, {2})
        rows[1]['reply_parent_id'] = 'first'
        part.check_plan(plan, rows, {2})
        rows[0]['text'] = '@helper Босс повержен!'
        trace = RequestTrace()
        with patch('urllib.request.urlopen', side_effect=[response(dict(data, basis=[1, 2], stance='direct')),
                                                         response({'text': 'Заслуженная победа!'})]) as calls:
            part.request_decision(self.cfg, rows, auto.AutoSettings(), request_trace=trace)
        payload = json.loads(json.loads(calls.call_args_list[1].args[0].data)['messages'][-1]['content'])
        self.assertEqual(payload['participation_mode'], 'observer_reaction')
        self.assertEqual(payload['participation_plan']['stance'], 'observer')
        self.assertIn('roles_filled', trace.diagnostics)
        roles = (SourceRole(1, 'bot'), SourceRole(2, 'owner'))
        self.assertTrue(part.impersonates_recipient('Подожду!', roles, (1, 2), [row(2, 'Подожди!')]))

    def test_only_exact_factory_prompts_migrate(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / 'autonomous.json'
            for old in part.LEGACY_AUTONOMOUS_PROMPTS:
                for prompt in (old, old + ' '):
                    auto.save_settings(path, replace(auto.AutoSettings(), autonomous_prompt=prompt))
                    self.assertEqual(auto.load_settings(path)[0].autonomous_prompt,
                                     part.DEFAULT_AUTONOMOUS_PROMPT if prompt == old else prompt)

    def test_reward_runtime_mention(self):
        messages = build_messages(self.cfg, 'viewer', 'Как дела?')
        self.assertTrue(any('приложение само добавит @логин' in item['content'].lower() for item in messages))

    async def test_mentions_and_replies_keep_adaptive_backoff(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            now = [1000.0]
            auto.save_settings(root / "autonomous.json", replace(auto.AutoSettings(), enabled=True,
                               min_messages=1, min_authors=1, pause_seconds=0,
                               check_min_seconds=12, check_max_seconds=20, settle_seconds=0, max_wait_seconds=0))
            controller = auto.Autonomous(self.cfg, root, clock=lambda: now[0], choose_delay=lambda low, high: low,
                                         emit=lambda *_: None)
            controller.connect(None, lambda: False)
            try:
                delays = []
                for step in range(4):
                    controller.receive(f":viewer{step}!v@h PRIVMSG #host :Сообщение номер {step}")
                    fut = Future()
                    fut.set_result(auto.Decision("silent", reason="no_reason"))
                    controller.pending = auto.Pending(fut, controller.generation, tuple(controller.buffer.messages),
                                                      frozenset({controller.buffer.sequence}), now[0],
                                                      history_ref=[None, None], review_ref=[None])
                    controller.pending.request_trace.selector_silent = True
                    await controller.tick()
                    delays.append(controller.next_check - now[0])
                self.assertEqual([round(delay, 1) for delay in delays], [13.2, 14.4, 15.6, 16.8])
                controller.receive(":asker!a@h PRIVMSG #host :@helper как игра?")
                controller.receive('@reply-parent-user-login=helper :other!a@h PRIVMSG #host :что за игра?')
                self.assertEqual(controller.consecutive_silents, 4)
                self.assertAlmostEqual(controller.next_check - now[0], 16.8)
                controller.choose_delay = lambda low, high: high
                controller.schedule()
                self.assertEqual(controller.next_check - now[0], 21)
                now[0] += 100
                controller.receive(':new!v@h PRIVMSG #host :Наконец победа!')
                self.assertEqual(controller.consecutive_silents, 0)
            finally:
                controller.close()

    def test_selector_model_and_allow_unaddressed_settings_validation_and_runtime(self):
        # Legacy autonomous.json without new keys loads with safe defaults.
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "autonomous.json"
            path.write_text(json.dumps({"version": 1, "revision": "old", "settings": {"enabled": True}}), encoding="utf-8")
            loaded, _ = auto.load_settings(path)
            self.assertTrue(loaded.allow_unaddressed)
            self.assertEqual(loaded.selector_model, "")

        # Invalid selector_model values are rejected.
        for bad in ("bad model", "sk-secret1234567890", "x" * 201, "model\nline"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                auto.validate_settings({"selector_model": bad})
        with self.assertRaises(ValueError):
            auto.validate_settings({"allow_unaddressed": "yes"})

        # Separate selector model is used ONLY for Stage 1; Generator keeps main model.
        rows = [row(1, "Выбил редкий скин!")]
        plan = part.Plan("reply", (1,), (1,), "viewer", "reaction", "Поздравить")
        models_used = []
        replies = iter((response(asdict(plan)), response({"text": "Красиво, поздравляю!"})))
        def fake_http(request, timeout):
            models_used.append(json.loads(request.data)["model"])
            return next(replies)
        settings = replace(auto.AutoSettings(), selector_model="fast-selector-mini")
        with patch("ai_client.urllib.request.urlopen", side_effect=fake_http):
            decision = part.request_decision(self.cfg, rows, settings)
        self.assertEqual(decision.action, "reply")
        self.assertEqual(models_used, ["fast-selector-mini", "primary"])

        # Disabling allow_unaddressed stops unaddressed target="" replies before generator.
        unaddressed_plan = part.Plan("reply", (1,), (1,), "", "reaction", "Общая реплика")
        strict_settings = replace(auto.AutoSettings(), allow_unaddressed=False)
        with patch("ai_client.urllib.request.urlopen", return_value=response(asdict(unaddressed_plan))) as http:
            decision = part.request_decision(self.cfg, rows, strict_settings)
        self.assertEqual(decision.action, "silent")
        self.assertEqual(http.call_count, 1)

    async def test_finish_history_keeps_original_pending_mode_after_live_switch(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            store = MessageHistory(root)
            auto.save_settings(root / "autonomous.json", replace(auto.AutoSettings(), enabled=True, mode="preview",
                               min_messages=1, min_authors=1, pause_seconds=0, check_min_seconds=0, check_max_seconds=0))
            controller = auto.Autonomous(self.cfg, root, clock=lambda: 1000.0, choose_delay=lambda a, b: a,
                                         emit=lambda *_: None, history_store=store)
            controller.connect(None, lambda: False)
            try:
                pending = auto.Pending(Future(), controller.generation, (row(1, "Привет чат"),), frozenset({1}),
                                       1000.0, history_ref=[None, None], review_ref=[None], mode="preview")
                auto.save_settings(root / "autonomous.json", replace(auto.AutoSettings(), enabled=True, mode="publish"))
                controller.refresh()
                await controller.finish_history(pending, "skipped", reason="settings_changed")
                self.assertEqual(store.safety_recent()[0]["scenario"], "preview")
            finally:
                controller.close()


if __name__ == "__main__":
    unittest.main()
