"""Real autonomous pipeline with fake HTTP and temporary durable greeting budgets."""

from dataclasses import asdict, replace
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from safety_fakes import stub_reviews
from test_autonomous import FakeExecutor
import autonomous as auto
import participation
from participation import Plan


def response(value):
    return io.BytesIO(json.dumps({'choices': [{'message': {'content': json.dumps(value)}}]}).encode())


class GreetingQuotaTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        stub_reviews(self)
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.now, self.monotonic = 10000., 5000.
        self.settings = replace(auto.AutoSettings(), enabled=True, min_messages=1, min_authors=1,
                                pause_seconds=0, check_min_seconds=0, check_max_seconds=0,
                                settle_seconds=0, max_wait_seconds=0)
        auto.save_settings(self.root / 'autonomous.json', self.settings)
        self.cfg = dict(TWITCH_CHANNEL='channel', TWITCH_BOT_NAME='helper', AI_MODEL='exact/primary',
                        AI_API_KEY='test-secret', AI_CHAT_URL='https://example.test/chat/completions',
                        AI_PROMPT='Ты Чунда — собеседница чата.')
        self.events = []
        self.restart()

    def tearDown(self):
        self.controller.close()
        self.temporary.cleanup()

    def restart(self):
        if hasattr(self, 'controller'):
            self.controller.close()
        self.controller = auto.Autonomous(dict(self.cfg), self.root, clock=lambda: self.now,
            monotonic_clock=lambda: self.monotonic, choose_delay=lambda low, high: low, emit=self.events.append)
        self.executor = FakeExecutor()
        self.controller.executor = self.executor
        self.controller.connect(None, lambda: False)

    async def batch(self, text, *, reply=False, http_error=False, after_selection=None, after_generation=None):
        self.controller.receive(f":viewer!viewer@host PRIVMSG #{self.controller.cfg['TWITCH_CHANNEL']} :{text}")
        self.controller.next_check = self.now
        await self.controller.tick()
        pending = self.controller.pending
        self.assertIsNotNone(pending)
        anchor = pending.messages[-1]['sequence']
        plan = Plan('reply', (anchor,), (anchor,), 'viewer', 'reaction', 'Поздороваться от себя') if reply else Plan('silent')
        calls = []
        def http(request, timeout):
            calls.append(json.loads(request.data))
            if http_error:
                raise TimeoutError('private payload')
            if len(calls) == 1:
                if after_selection:
                    after_selection()
                return response(asdict(plan))
            if after_generation:
                after_generation()
            return response({'text': 'Привет!'})
        function, *args = self.executor.calls[-1]
        with patch('ai_client.urllib.request.urlopen', side_effect=http):
            try:
                result = function(*args, **self.executor.kwargs[-1])
            except Exception as exc:
                pending.future.set_exception(exc)
            else:
                pending.future.set_result(result)
        await self.controller.tick()
        return calls

    def advance(self, seconds):
        self.now += seconds
        self.monotonic += seconds

    def quota(self):
        return json.loads((self.root / 'autonomous-quota.json').read_text(encoding='utf-8'))

    async def test_silent_greeting_is_paid_once_and_600_second_boundary_is_exact(self):
        self.assertEqual(len(await self.batch('ку')), 1)
        self.assertEqual(self.quota()['greeting_checks'], {'channel': self.now})
        self.advance(599)
        self.assertEqual(await self.batch('привет'), [])
        self.advance(1)
        self.assertEqual(len(await self.batch('куку')), 1)

    async def test_restart_preserves_greeting_budget(self):
        await self.batch('ку')
        self.restart()
        self.advance(1)
        self.assertEqual(await self.batch('привет'), [])

    async def test_direct_and_content_messages_are_not_suppressed_by_greeting_budget(self):
        await self.batch('ку')
        self.advance(1)
        self.assertEqual(len(await self.batch('Чунда, как дела?')), 1)
        self.advance(1)
        self.assertEqual(len(await self.batch('Почему щит не работает?')), 1)

    async def test_other_channel_has_its_own_budget(self):
        await self.batch('ку')
        self.controller.cfg['TWITCH_CHANNEL'] = 'another'
        self.advance(1)
        self.assertEqual(len(await self.batch('привет')), 1)
        self.assertEqual(set(self.quota()['greeting_checks']), {'channel', 'another'})

    async def test_reservation_rechecks_cooldown_before_greeting_only_http(self):
        before = self.controller.before_request
        def concurrent_reservation(*args, **kwargs):
            self.controller.greeting_checks['channel'] = self.now
            return before(*args, **kwargs)
        with patch.object(self.controller, 'before_request', side_effect=concurrent_reservation):
            self.assertFalse(await self.batch('ку'))

    async def test_changed_greeting_budget_does_not_drop_mixed_content_opportunity(self):
        self.controller.receive(':other!other@host PRIVMSG #channel :Победил сложного босса')
        before = self.controller.before_request
        def concurrent_reservation(*args, **kwargs):
            self.controller.greeting_checks['channel'] = self.now
            return before(*args, **kwargs)
        with patch.object(self.controller, 'before_request', side_effect=concurrent_reservation):
            calls = await self.batch('ку')
        self.assertEqual(len(calls), 1)
        self.assertFalse(self.controller.pending)

    async def test_network_failure_still_consumes_greeting_attempt(self):
        self.assertEqual(len(await self.batch('ку', http_error=True)), 1)
        self.assertEqual(self.quota()['greeting_checks'], {'channel': self.now})
        self.advance(1)
        self.assertEqual(await self.batch('привет'), [])

    async def test_generator_does_not_reserve_a_second_greeting(self):
        calls = await self.batch('ку', reply=True)
        self.assertEqual(len(calls), 2)
        self.assertEqual(len(self.quota()['requests']), 2)
        self.assertEqual(self.quota()['greeting_checks'], {'channel': self.now})

    async def test_reward_between_stages_stops_generation_but_keeps_paid_attempt(self):
        calls = await self.batch('ку', reply=True, after_selection=self.controller.interrupt)
        self.assertEqual(len(calls), 1)
        self.assertEqual(self.quota()['greeting_checks'], {'channel': self.now})
        self.assertFalse(self.controller.quota)

    async def test_new_substantive_continuation_after_selection_cancels_old_greeting(self):
        def continued():
            self.controller.receive(':viewer!viewer@host PRIVMSG #channel :да пойдёт, устал немного')
        calls = await self.batch('ку', reply=True, after_selection=continued)
        self.assertEqual(len(calls), 1)
        self.assertFalse(self.controller.quota)

    async def test_continuation_during_generator_preparation_cancels_before_http(self):
        viewer_messages = participation._viewer_messages
        def continued(*args, **kwargs):
            self.controller.receive(':viewer!viewer@host PRIVMSG #channel :да пойдёт, устал немного')
            return viewer_messages(*args, **kwargs)
        with patch('participation._viewer_messages', side_effect=continued):
            calls = await self.batch('ку', reply=True)
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(self.quota()['requests']), 1)
        self.assertEqual(self.quota()['greeting_checks'], {'channel': self.now})
        self.assertFalse(self.controller.quota)
        self.assertFalse(self.controller.recent_candidates)
        self.assertFalse(self.controller.recent_replies)

    async def test_new_substantive_continuation_after_generation_prevents_publication(self):
        def continued():
            self.controller.receive(':viewer!viewer@host PRIVMSG #channel :да пойдёт, устал немного')
        calls = await self.batch('ку', reply=True, after_generation=continued)
        self.assertEqual(len(calls), 2)
        self.assertFalse(self.controller.quota)

    async def test_expiration_before_http_rolls_back_both_reservations(self):
        write = self.controller.write_quota
        def slow_write(*args):
            write(*args)
            self.advance(31)
        with patch.object(self.controller, 'write_quota', side_effect=slow_write):
            calls = await self.batch('ку')
        self.assertEqual(calls, [])
        self.assertEqual(self.quota()['requests'], [])
        self.assertEqual(self.quota()['greeting_checks'], {})
        self.assertEqual(self.controller.greeting_checks, {})

    async def test_storage_failure_restores_in_memory_greeting_state_and_blocks_http(self):
        with patch.object(auto, 'write_json', side_effect=OSError('private path')):
            calls = await self.batch('ку')
        self.assertEqual(calls, [])
        self.assertTrue(self.controller.quota_error)
        self.assertEqual(self.controller.greeting_checks, {})

    async def test_old_quota_is_read_without_resetting_other_counters(self):
        auto.write_json(self.root / 'autonomous-quota.json',
                        dict(times=[self.now - 100], requests=[self.now - 100], last_text='старый ответ'))
        self.restart()
        self.assertEqual(self.controller.quota, [self.now - 100])
        self.assertEqual(self.controller.requests, [self.now - 100])
        self.assertEqual(self.controller.greeting_checks, {})
        self.assertFalse(self.controller.quota_error)

    async def test_invalid_greeting_metadata_fails_closed(self):
        for value in [[], {'channel': True}, {'channel': float('nan')}, {'Invalid Channel': self.now}]:
            with self.subTest(value=value):
                auto.write_json(self.root / 'autonomous-quota.json',
                                dict(times=[], requests=[], greeting_checks=value))
                self.restart()
                self.assertTrue(self.controller.quota_error)


if __name__ == '__main__':
    unittest.main()
