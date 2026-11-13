"""Autonomous routing, strict compact protocol and unpaid local skips."""

from dataclasses import asdict
import json
import unittest
from unittest.mock import patch

from autonomous import AutoSettings
from ai_client import RequestTrace
from conversation_roles import SourceRole
import participation as part


def row(sequence, text, author='viewer', **metadata):
    return dict(sequence=sequence, text=text, author=author, user_id='123',
                time=100 + sequence, **metadata)


class EconomyTests(unittest.TestCase):
    def setUp(self):
        self.cfg = dict(AI_MODEL='exact/primary', AI_API_KEY='test-key',
                        TWITCH_CHANNEL='host', TWITCH_BOT_NAME='helper',
                        AI_PROMPT='Ты Чунда — собеседница чата.')

    def run_plan(self, rows, plan, text='Привет!', **kwargs):
        with patch('participation.request_completion', side_effect=[json.dumps(plan),
                   json.dumps({'text': text})]) as api:
            result = part.request_decision(self.cfg, rows, AutoSettings(), **kwargs)
        return result, api

    def test_local_ack_skip_has_no_api_or_budget_attempts(self):
        trace = RequestTrace()
        with patch('participation.request_completion', return_value=json.dumps(asdict(part.Plan('silent')))) as api:
            result = part.request_decision(self.cfg, [row(1, 'Почему щит не работает?'), row(2, 'ага')],
                                           AutoSettings(), new_ids={2}, request_trace=trace)
        self.assertEqual(result.action, 'silent')
        api.assert_not_called()
        self.assertEqual(trace.counts(), (0, 0, 0))

    def test_local_greeting_cooldown_never_calls_api(self):
        with patch('participation.request_completion') as api:
            result = part.request_decision(self.cfg, [row(1, 'ку')], AutoSettings(), greeting_ready=False)
        self.assertEqual(result.action, 'silent')
        api.assert_not_called()

    def test_compact_silent_and_legacy_silent_are_both_strict(self):
        self.assertEqual(part.parse_plan('{"action":"silent","reason":"no_reason"}'), part.Plan('silent'))
        self.assertEqual(part.parse_plan(json.dumps(asdict(part.Plan('silent')))), part.Plan('silent'))
        for raw in ['{"action":"silent","reason":"no_reason","text":""}',
                    '{"action":"silent","reason":"no_reason","reason":"offtopic"}',
                    '{"action":"silent","reason":[]}',
                    '{"action":"silent","reason":"answer"}']:
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                part.parse_plan(raw)

    def test_compact_roles_ground_identity_locally(self):
        plan = dict(action='reply', conversation=[1], basis=[1], target='viewer', reason='answer',
                    intent='Ответить зрителю', topic='самочувствие Чунды',
                    source_roles=[dict(id=1, subject='самочувствие Чунды')])
        result, api = self.run_plan([row(1, 'Чунда, как дела?')], plan, text='Всё хорошо.')
        self.assertEqual(result.action, 'reply')
        payload = json.loads(api.call_args_list[1].args[2][-1]['content'])
        role = payload['participation_plan']['source_roles'][0]
        self.assertEqual((role['kind'], role['login']), ('bot', 'helper'))
        self.assertEqual(payload['participation_mode'], 'direct_reply')

    def test_generic_smalltalk_gets_observer_mode(self):
        trace = RequestTrace()
        plan = asdict(part.Plan('reply', (1,), (1,), 'viewer', 'reaction', 'Поздороваться от себя'))
        result, api = self.run_plan([row(1, 'ку')], plan, request_trace=trace)
        self.assertEqual(result.action, 'reply')
        self.assertTrue(trace.considers_greeting)
        payload = json.loads(api.call_args_list[1].args[2][-1]['content'])
        self.assertEqual(payload['participation_mode'], 'observer_greeting')

    def test_unknown_smalltalk_cannot_be_personal_answer(self):
        plan = asdict(part.Plan('reply', (1,), (1,), 'viewer', 'answer', 'Рассказать как мои дела'))
        result, api = self.run_plan([row(1, 'как дела?')], plan)
        self.assertEqual(result.action, 'silent')
        self.assertEqual(api.call_count, 1)

    def test_general_greeting_rejects_personal_status_even_if_generator_ignores_mode(self):
        plan = asdict(part.Plan('reply', (1,), (1,), 'viewer', 'reaction', 'Поздороваться от себя'))
        for text in ['Ку! Дела заебись, сижу тут.', 'Привет, у меня всё хорошо.', 'Ку! Слежу за чатом.']:
            with self.subTest(text=text):
                result, api = self.run_plan([row(1, 'ку')], plan, text=text)
                self.assertEqual(result.action, 'silent')
                self.assertEqual(api.call_count, 2)

    def test_screenshot_uses_latest_content_as_new_opportunity(self):
        rows = [row(1, 'ку'), row(2, 'как дела?'), row(3, 'да пойдёт, устал немного')]
        plan = asdict(part.Plan('reply', (3,), (3,), 'viewer', 'reaction', 'Поддержать усталого зрителя'))
        result, api = self.run_plan(rows, plan, text='Отдохни немного.')
        self.assertEqual(result.basis, (3,))
        selection = json.loads(api.call_args_list[0].args[2][-1]['content'])
        self.assertEqual(selection['new_message_ids'], [3])
        generation = json.loads(api.call_args_list[1].args[2][-1]['content'])
        self.assertEqual(generation['participation_mode'], 'observer_reaction')

    def test_stale_greeting_cannot_be_an_old_basis_with_fake_novelty(self):
        rows = [row(1, 'ку'), row(2, 'как дела?'), row(3, 'устал немного')]
        plan = asdict(part.Plan('reply', (1, 2), (1, 2), 'viewer', 'reaction', 'Поздороваться'))
        with patch('participation.request_completion', return_value=json.dumps(plan)) as api:
            with self.assertRaises(part.ParticipationError):
                part.request_decision(self.cfg, rows, AutoSettings())
        self.assertEqual(api.call_count, 1)

    def test_direct_bot_smalltalk_survives_generic_greeting_cooldown(self):
        plan = asdict(part.Plan('reply', (1,), (1,), 'viewer', 'answer', 'Ответить о себе'))
        result, api = self.run_plan([row(1, 'Чунда, как дела?')], plan,
                                    greeting_ready=False, text='Всё хорошо.')
        self.assertEqual(result.action, 'reply')
        self.assertEqual(api.call_count, 2)

    def test_malformed_compact_roles_never_start_generation(self):
        base = dict(action='reply', conversation=[1], basis=[1], target='viewer', reason='reaction',
                    intent='Поддержать', topic='победа')
        for role in [dict(id=True, subject='победа'), dict(id=1, subject='победа', surprise='x'),
                     dict(id=1, subject='победа', linked_to=9, relation='нет такого сообщения'),
                     dict(id=1, subject='победа', kind='bot')]:
            with self.subTest(role=role), patch('participation.request_completion',
                 return_value=json.dumps({**base, 'source_roles': [role]})) as api:
                with self.assertRaises(part.ParticipationError):
                    part.request_decision(self.cfg, [row(1, 'Победил босса')], AutoSettings())
                self.assertEqual(api.call_count, 1)


if __name__ == '__main__':
    unittest.main()
