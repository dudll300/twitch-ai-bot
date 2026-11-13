"""High precision opportunity filtering; no model, clock or storage."""

import unittest

from conversation_roles import SourceRole
from participation_gate import gate_candidates, message_kind


def row(sequence, text, author='viewer', user_id='123'):
    return dict(sequence=sequence, text=text, author=author, user_id=user_id, time=100 + sequence)


class GateTests(unittest.TestCase):
    def gate(self, rows, new_ids=None, *, greeting_ready=True, kinds=None):
        hints = [SourceRole(r['sequence'], (kinds or {}).get(r['sequence'], 'unknown')) for r in rows]
        return gate_candidates(rows, {r['sequence'] for r in rows} if new_ids is None else new_ids,
                               hints, greeting_ready=greeting_ready)

    def test_short_forms_use_complete_messages(self):
        for text, expected in [('Ку!!!', 'greeting'), ('Привет :)', 'greeting'),
                               ('как дела?', 'wellbeing'), ('УГУ.', 'acknowledgement'),
                               ('ага, а почему щит не работает?', 'content'),
                               ('Передай привет разработчикам этой карты', 'content'),
                               ('Выбил редкий скин!', 'content')]:
            with self.subTest(text=text):
                self.assertEqual(message_kind(text), expected)

    def test_screenshot_continuation_retires_old_smalltalk(self):
        rows = [row(1, 'ку'), row(2, 'как дела?'), row(3, 'устал немного')]
        gate = self.gate(rows)
        self.assertEqual(gate.candidate_ids, frozenset({3}))
        self.assertEqual(gate.greeting_ids, frozenset())

    def test_greeting_is_allowed_only_when_budget_is_ready(self):
        rows = [row(1, 'ку')]
        self.assertEqual(self.gate(rows).greeting_ids, frozenset({1}))
        self.assertEqual(self.gate(rows, greeting_ready=False).candidate_ids, frozenset())

    def test_new_ack_does_not_reactivate_old_question(self):
        rows = [row(1, 'Как работает щит?'), row(2, 'ага')]
        self.assertFalse(self.gate(rows, {2}).candidate_ids)

    def test_direct_bot_reply_bypasses_smalltalk_gate(self):
        rows = [row(1, 'как дела?'), row(2, 'ага')]
        gate = self.gate(rows, greeting_ready=False, kinds={1: 'bot', 2: 'bot'})
        self.assertEqual(gate.candidate_ids, frozenset({1, 2}))
        self.assertEqual(gate.direct_bot_ids, frozenset({1, 2}))
        self.assertFalse(gate.greeting_ids)

    def test_known_other_recipient_is_not_a_bot_or_generic_greeting(self):
        rows = [row(1, 'как дела?')]
        gate = self.gate(rows, kinds={1: 'owner'})
        self.assertFalse(gate.direct_bot_ids)
        self.assertFalse(gate.greeting_ids)
        self.assertEqual(gate.candidate_ids, frozenset({1}))

    def test_substantive_new_content_survives_cooldown(self):
        rows = [row(1, 'ку'), row(2, 'А почему щит не работает?', 'other', '456')]
        self.assertEqual(self.gate(rows, greeting_ready=False).candidate_ids, frozenset({2}))

    def test_future_or_unknown_ids_never_become_candidates(self):
        self.assertFalse(self.gate([row(1, 'Победил босса')], {999}).candidate_ids)

    def test_other_author_does_not_retire_greeting(self):
        rows = [row(1, 'ку'), row(2, 'Победил босса', 'other', '456')]
        self.assertEqual(self.gate(rows).greeting_ids, frozenset({1}))

    def test_conflicting_ids_do_not_merge_same_login(self):
        rows = [row(1, 'ку'), row(2, 'Победил босса', user_id='456')]
        self.assertEqual(self.gate(rows).greeting_ids, frozenset({1}))

    def test_inputs_are_not_mutated(self):
        rows = [row(1, 'КУ!!!')]
        before = [dict(r) for r in rows]
        self.gate(rows)
        self.assertEqual(rows, before)


if __name__ == '__main__':
    unittest.main()
