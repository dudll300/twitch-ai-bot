"""Pure, high-precision filtering of new autonomous opportunities before HTTP."""

from dataclasses import dataclass
import re


GREETING_INTERVAL_SECONDS = 600
_GREETINGS = frozenset({
    'ку', 'куку', 'кукусики', 'привет', 'приветик', 'приветики', 'приветы', 'прив', 'првт',
    'здравствуйте', 'драсте', 'здрасте', 'дарова', 'здарова', 'дратути', 'салют',
    'доброе утро', 'добри утра', 'добрый день', 'добрый вечер', 'доброй ночи',
    'хай', 'хей', 'хэллоу', 'йоу', 'hi', 'hello', 'hey', 'yo',
    'всем привет', 'всем ку', 'всем хай', 'всем приветы',
    'привет всем', 'привет чат', 'ку всем', 'хай всем',
})
_WELLBEING = frozenset({
    'как дела', 'как ты', 'как вы', 'как жизнь', 'как оно', 'как сам', 'как сама',
    'как поживаете', 'как поживаешь', 'как настроение', 'как делишки',
})
_ACKNOWLEDGEMENTS = frozenset({
    'ага', 'ага да', 'угу', 'ок', 'окей', 'оки', 'ок да', 'ну ок',
    'понятно', 'ясно', 'пон', 'а пон', 'аа пон', 'ааа пон', 'понял', 'поняла',
    'спасибо', 'спс', 'сяб', 'сябки',
    'ахах', 'ахаха', 'ахахах', 'ахахаха', 'хах', 'хаха', 'хахах', 'хахаха',
    'лол', 'кек', 'кекв', 'жиза', 'база', 'плюс', 'согл', 'согласен', 'согласна',
    'ну да', 'да', 'нет', 'лан', 'ладно', 'хз', 'мб', 'норм', 'найс', 'имба',
    'кринж', 'ой', 'блин', 'ого', 'вау', 'жесть', 'ура', 'гг', 'gg', 'rip', 'рип',
    'f', 'ф', 'w', 'l', 'реально', 'правда', 'точно', 'факт', 'факты',
})
_LAUGH_RE = re.compile(r'^(?:(?:а?ха){2,}х?|хп(?:хп)+|а?пх(?:а?х)+|хех(?:ех)*|лол+|кек+)$')
_KNOWN_EMOTES = frozenset({
    'kekw', 'lul', 'lulw', 'omegalul', 'pog', 'poggers', 'pogchamp', 'sadge', 'madge',
    'bedge', 'copium', 'clueless', 'aware', 'huh', 'ayaya', 'icant', 'based', 'mods',
    'yep', 'nopers', 'monkas', 'pepega', 'pepelaugh', 'biblethump', 'catjam', 'kreygasm',
    'kappa', 'residentSleeper'.casefold(), 'notlikethis', 'feelsgoodman', 'feelsbadman',
})
_GREETING_EMOTES = frozenset({'heyguys', 'vohiyo'})
_GREETING_EMOTE_RE = re.compile(r'^[a-z0-9_]+(?:HI|Hi|Hey|Wave|Hello)$')
_CAMEL_EMOTE_RE = re.compile(r'^(?:[a-z0-9]+[A-Z][a-zA-Z0-9]*|[A-Z]{2,}[a-z]+[A-Z]?[a-zA-Z0-9]*|[A-Z][a-z]+[A-Z][a-zA-Z0-9]*)$')


def _is_twitch_emote(token: str) -> bool:
    if not token.isascii() or not token.isalnum():
        return False
    low = token.casefold()
    return low in _KNOWN_EMOTES or low in _GREETING_EMOTES or bool(_CAMEL_EMOTE_RE.fullmatch(token))


def _is_greeting_emote(token: str) -> bool:
    if not token.isascii():
        return False
    return token.casefold() in _GREETING_EMOTES or bool(_GREETING_EMOTE_RE.fullmatch(token))


@dataclass(frozen=True)
class GateResult:
    candidate_ids: frozenset[int]
    greeting_ids: frozenset[int]
    direct_bot_ids: frozenset[int]
    reason: str = 'no_reason'


def message_kind(text: str) -> str:
    raw_tokens = re.findall(r'\w+', text)
    if not raw_tokens:
        return 'acknowledgement'
    emotes = [token for token in raw_tokens if _is_twitch_emote(token)]
    words = [token.casefold().replace('ё', 'е') for token in raw_tokens if not _is_twitch_emote(token)]
    if not words:
        if any(_is_greeting_emote(token) for token in emotes):
            return 'greeting'
        return 'acknowledgement'
    normalized = ' '.join(words)
    if normalized in _GREETINGS:
        return 'greeting'
    if normalized in _WELLBEING:
        return 'wellbeing'
    if normalized in _ACKNOWLEDGEMENTS or _LAUGH_RE.fullmatch(normalized):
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
        elif (hint is not None and hint.kind in {'owner', 'viewer'}
              and re.match(r'^\s*@[a-zA-Z0-9_]{1,25}\b', row['text'])
              and message_kind(re.sub(r'^\s*@[a-zA-Z0-9_]{1,25}\b[\s,:!-]*', '', row['text']))
              in {'acknowledgement', 'greeting'}):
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
