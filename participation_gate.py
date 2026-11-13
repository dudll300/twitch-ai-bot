"""Pure, high-precision filtering of new autonomous opportunities before HTTP."""

from dataclasses import dataclass
import re


GREETING_INTERVAL_SECONDS = 600
_GREETINGS = frozenset({'ку', 'куку', 'привет', 'приветик', 'здравствуйте',
                        'добрый день', 'добрый вечер', 'hi', 'hello'})
_WELLBEING = frozenset({'как дела', 'как ты', 'как вы', 'как жизнь'})
_ACKNOWLEDGEMENTS = frozenset({'ага', 'угу', 'ок', 'окей', 'понятно', 'ясно', 'спасибо'})


@dataclass(frozen=True)
class GateResult:
    candidate_ids: frozenset[int]
    greeting_ids: frozenset[int]
    direct_bot_ids: frozenset[int]
    reason: str = 'no_reason'


def message_kind(text: str) -> str:
    normalized = ' '.join(re.findall(r'\w+', text.casefold().replace('ё', 'е')))
    if normalized in _GREETINGS:
        return 'greeting'
    if normalized in _WELLBEING:
        return 'wellbeing'
    if normalized in _ACKNOWLEDGEMENTS:
        return 'acknowledgement'
    return 'content'


def _same_author(left, right):
    if left.get('user_id') and right.get('user_id'):
        return left['user_id'] == right['user_id']
    return left['author'].casefold() == right['author'].casefold()


def greeting_superseded(original, basis, current):
    """A later substantive turn closes an observer's old greeting opportunity."""
    anchors = [row for row in original if row['sequence'] in basis]
    return any(row['sequence'] > anchor['sequence'] and _same_author(anchor, row)
               and message_kind(row['text']) == 'content'
               for anchor in anchors for row in current)


def personal_greeting_answer(text):
    """Narrow guard for status reports inside an unsolicited greeting, not general replies."""
    return bool(re.search(r'\b(?:у меня|мои дела|сижу|слежу|чувствую себя)\b'
                          r'|\bдела\s*[-—:]?\s*(?:хорош|отлич|норм|заеб|плох|так себе)', text, re.I))


def gate_candidates(messages, new_ids, hints, *, greeting_ready: bool) -> GateResult:
    """Unknown content remains eligible; only complete narrow forms are skipped."""
    by_id = {hint.id: hint for hint in hints}
    kinds = {row['sequence']: message_kind(row['text']) for row in messages}
    candidates, greetings, direct = set(), set(), set()
    for row in messages:
        sequence = row['sequence']
        if sequence not in new_ids:
            continue
        hint = by_id.get(sequence)
        kind = kinds[sequence]
        if hint is not None and hint.kind == 'bot':
            candidates.add(sequence)
            direct.add(sequence)
        elif kind == 'acknowledgement':
            continue
        elif kind in {'greeting', 'wellbeing'} and (hint is None or hint.kind in {'unknown', 'group'}):
            continued = any(other['sequence'] > sequence and _same_author(row, other)
                            and kinds[other['sequence']] == 'content' for other in messages)
            if greeting_ready and not continued:
                candidates.add(sequence)
                greetings.add(sequence)
        else:
            candidates.add(sequence)
    return GateResult(frozenset(candidates), frozenset(greetings), frozenset(direct))
