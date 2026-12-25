"""Small evidence ledger shared by selection, generation and public history.

This is deliberately not a general language parser. Local cues are conservative;
unresolved subjects and links stay unknown. Model summaries never become facts.
"""

from dataclasses import dataclass
from datetime import datetime, timezone
import re

from privacy import protocol_id
from participation_gate import message_kind


PLAN_TEXT_LIMIT = 240


SCENE_RULES = (
    "Различай автора, адресата, исполнителя и объект. О чужом адресате говори в третьем лице. "
    "Сверяй цитаты и порядок событий. Намерение, вопрос и пересказ не доказывают факт. "
    "Сохраняй исходное написание названий. "
)


@dataclass(frozen=True)
class SceneLink:
    source: int
    target: int
    kind: str
    evidence: str


LINK_KINDS = {"answer", "partial", "clarification", "correction", "continuation", "cancels", "reported_speech"}
QUESTION = re.compile(r"\b(?:когда|почему|зачем|как|есть ли|можно ли|кто|сколько)\b", re.I)
DECLARATIVE = re.compile(r"\b(?:понял[аи]?|понимаю|знаю|знаем|выяснил[аи]?|вот|потому\s+что)\s*,?\s*$", re.I)
_ARRIVAL = r"(?:(?:при|за)ш(?:[её]л|л[аи])|(?:подключил|вернул|присоединил)(?:ся|[аи]сь))"
_SHORT_QUESTION = (
    r"^\s*(?:@[a-z0-9_]{1,25}[,:]?\s+)?(?:(?:а|ну|уже|вчера|сегодня|только|что|сейчас)\s+){0,3}"
)
# Keep a narrow tail for new past-tense cues. In "Пришла посылка?"
# the noun after the verb is an explicit subject, not a chat recipient.
_QUESTION_TAIL = (
    r"(?:\s+(?:уже|только|что|сейчас|сегодня|недавно|домой|сюда|играть|стримить|стрим|"
    r"на стрим|в чат|к нам|с работы)){0,3}\s*\?"
)
_ARRIVAL_QUESTION = re.compile(_SHORT_QUESTION + _ARRIVAL + _QUESTION_TAIL, re.I)
PERSONAL = re.compile(
    r"\b(?:ты|тебе|тебя|твой|твоя|тво[её]|твои|твоих|твоим|твоими|твоего|твоему|твоей|твою|"
    r"вы сегодня|с вами|у вас|для вас|к вам|"
    r"работаешь|играешь|сыграешь|поиграешь|стримишь|постримишь|пойд[её]шь|будешь|обещай|"
    r"смотришь|знаешь|думаешь|хочешь|любишь|"
    r"пикнешь|возьм[её]шь|покажешь|расскажешь|скажешь|ответишь|поставишь|включишь|"
    r"сделаешь|купишь|пройд[её]шь|зайд[её]шь|верн[её]шься|планируешь|собираешься)\b"
    # Past tense alone does not establish a second person. Preserve short
    # subjectless questions such as "Устала сегодня?".
    r"|" + _SHORT_QUESTION + r"(?:устал|смотрел|видел|слышал|слушал)[аи]?\b(?=[^.!?]*\?)"
    r"|" + _ARRIVAL_QUESTION.pattern +
    r"|" + _SHORT_QUESTION + r"(?:начал[аи]?|проснул(?:ся|[аи]сь))" + _QUESTION_TAIL, re.I)
HELPLESS_DISCLAIMER = re.compile(
    r"\b(?:"
    r"(?:ну\s+)?я\s+(?:(?:вообще|тут|сама?|даже|лично|честно|вроде)\s+){0,2}"
    r"(?:не\s+знаю|не\s+в\s+курсе|без\s+понятия|понятия\s+не\s+имею|не\s+могу\s+(?:знать|сказать|подсказать))"
    r"|без\s+понятия|понятия\s+не\s+имею|не\s+в\s+курсе"
    r"|не\s+знаю(?:\s*,?\s+(?:про\s+это|об\s+этом|что\s+(?:она|он|стример|тут|там))|(?=\s*(?:$|[.!?…])))"
    r"|не\s+знаю\s*,\s*(?:все\s+ли|нужн\w*|надо\s+ли|стоит\s+ли|откуда|куда|зачем|сколько|какие|какой|какая)\b[^.!?]{0,40},\s*но\b"
    r"|откуда\s+мне\s+знать"
    r"|я\s+(?:не\s+стример\w*|(?:только|просто)\s+бот)"
    r"|спроси(?:те)?\s+у\s+(?:стример\w*|не[её]|него|хозя\w*|владел\w*)"
    r"|я\s+за\s+(?:не[её]|него|стример\w*)\s+не\s+(?:решаю|отвечаю|знаю|отчитываюсь)"
    r")\b", re.I)
ACK = re.compile(r"\s*(?:ага|угу|да|ну да|понятно|ясно|спасибо|ок(?:ей)?|лол|хаха)[.! ,]*\s*", re.I)
REPORTED = re.compile(r"\b(я|[а-яёa-z][\w-]{1,40})\s+(?:ещ[её]\s+)?"
                      r"(?:говорил[аи]?|сказал[аи]?|писал[аи]?|считал[аи]?)\b", re.I)
NON_NAMES = frozenset((
    "неделе неделя неделю году месяц дня днях вчера сегодня завтра позавчера утром днём днем вечером ночью "
    "сейчас уже раньше недавно тут там здесь мне тебе нам вам им ему ей мы вы они люди все всё новостях чате "
    "стриме игре потом сначала так тоже это когда где как почему ещё еще же не ведь даже просто блин"
).split())
PAST_ACTION = r"(?:купил[аи]?|забрал[аи]?|сделал[аи]?|вкачал[аи]?|победил[аи]?|приготовил[аи]?|сварил[аи]?|исп[её]к(?:ла|ли)?|отменил(?:[аи](?:сь)?|ся|ось)?)"
SPEECH = r"(?:говорил[аи]?|сказал[аи]?|писал[аи]?|считал[аи]?|утверждал[аи]?|называл[аи]?)"
DENIAL = re.compile(r"\b(?:(я|ты|он|она|мы|вы|они)\s*)?не\s+(?:" + SPEECH + "|" + PAST_ACTION + r"|хотел[аи]?|планировал[аи]?|собирал[аи]?сь)\b", re.I)
REQUEST = re.compile(r"^\s*(?:@[a-z0-9_]{1,25}\s+)?(?:(?:а|ну|пожалуйста)\s+)*(?:отменишь|отмените|отмени|вернёшь|вернете|верни|покажешь|покажите|покажи|сделаешь|сделайте|сделай|приготовишь|приготовьте|приготовь|можешь|можете)\b", re.I)
UNCERTAIN = re.compile(r"\b(?:кажется|вроде|возможно|может\s+быть|наверное|не знаю|не уверен\w*|только часть)\b", re.I)
HYPOTHETICAL = re.compile(r"\bесли\b|\b(?:" + PAST_ACTION + r")\s+бы\b", re.I)
RELATIVE = re.compile(r"\b(?:мама|папа|брат|сестра|друг|подруга|дедушка|бабушка|муж|жена)\b", re.I)
MODAL = (
    ("averted", re.compile(r"\bчуть\s+не\s+\w+", re.I)),
    ("cancelled", re.compile(r"\b(?:передумал[аи]?|отказал[аи]?сь|не\s+стал[аи]?|решил[аи]?\s+не)\b", re.I)),
    ("intended", re.compile(r"\b(?:хотел[аи]?|собирал[аи]?сь|планировал[аи]?)\b", re.I)),
    ("completed", re.compile(r"\b" + PAST_ACTION + r"\b", re.I)),
)


def _is_question(text):
    return "?" in text or any(not DECLARATIVE.search(text[:cue.start()]) for cue in QUESTION.finditer(text))


def _possible_name(word):
    return word.casefold() not in NON_NAMES and not UNCERTAIN.fullmatch(word)


def _terms(text):
    tokens = set(re.findall(r"[\w]+", text.casefold()))
    terms = {word[:5] for word in tokens if len(word) >= 4} - {"когда", "потом", "сегод", "потом", "просто", "можно"}
    # Shared vocabulary for the same public game concept, not person identity.
    if any(re.fullmatch(r"(?:бп|пропуск\w*|лвл\w*|левел\w*|уров\w*|вкач\w*|прокач\w*)", w) for w in tokens):
        terms.add("level_progress")
    return terms


def _actor(prefix, author):
    """Only explicit local subjects; never infer an actor from a recipient."""
    prefix = re.sub(r"^\s*@[a-z0-9_]{1,25}\s+", "", prefix, flags=re.I).strip()
    # 'Я маме приготовил' is still the author; 'мне приготовили' stays unknown.
    if (re.fullmatch(r"(?:(?:а|но|ну|блин)\s+)?я\b[^.!?,;:]{0,70}", prefix, re.I)
            and not RELATIVE.search(prefix) and not re.search(r"\b(?:что|кто|когда|если)\b", prefix, re.I)):
        return author
    relatives = list(RELATIVE.finditer(prefix))
    if (len(relatives) == 1 and len(prefix[relatives[0].end():].split()) <= 5
            and not re.search(r"[.!?,;:]|\b(?:или|и|я|ты|мы|вы|что|кто|если|как)\b", prefix, re.I)):
        return {"kind": "third_party", "name": relatives[0][0], "evidence": relatives[0][0]}
    named = re.fullmatch(r"([А-ЯЁ][а-яё-]{1,40})(?:\s+(?:уже|вчера|сегодня|тоже))?", prefix)
    if named and _possible_name(named[1]) and named[1].casefold() not in {"он", "она", "ты", "кто", "что"}:
        return {"kind": "third_party", "name": named[1]}
    return {"kind": "unknown"}


def _statement(row):
    text = row["text"]
    speaker = {"kind": "author", "login": row["author"], "user_id": protocol_id(row.get("user_id", ""))}
    reported = next((match for match in REPORTED.finditer(text) if _possible_name(match[1])), None)
    result = {"evidence": text[:PLAN_TEXT_LIMIT], "state": "unknown", "subject": {"kind": "unknown"}}
    denial = DENIAL.search(text)
    if denial and reported and denial.start() <= reported.start() < denial.end():
        reported = None
    if reported:
        name = reported[1]
        # Quotation owner is not the actor of an event inside that quotation.
        if name.casefold() not in {"я", "ты", "он", "она", "кто", "что"}:
            owner = {"kind": "third_party", "name": name}
        elif name.casefold() != "я":
            owner = {"kind": "unknown", "name": name}
        else:
            owner = speaker
        result.update(quoted_speaker=owner, attribution="reported", evidence=text[reported.start():][:PLAN_TEXT_LIMIT])
    if denial and not re.search(r"\bчуть\s+$", text[:denial.start()], re.I):
        # Includes the common chat spelling 'ЯНЕ ГОВОРИЛ', without inventing
        # a person named ЯНЕ or extracting an embedded denied event as a fact.
        result.update(state="denied", state_evidence=denial[0], polarity="negative")
        if not reported and denial[1] and denial[1].casefold() == "я":
            result["subject"] = speaker
        elif not reported and not denial[1]:
            result["subject"] = _actor(text[:denial.start()], speaker)
        for state, pattern in (("hypothetical", HYPOTHETICAL), ("uncertain", UNCERTAIN)):
            if pattern.search(text[:denial.start()]):
                result.update(state=state)
                break
        else:
            if "?" in text:
                result.update(state="questioned")
        return result
    request = REQUEST.search(text)
    if request:
        result.update(state="requested", state_evidence=request[0].strip())
        return result
    for state, pattern in MODAL:
        cue = pattern.search(text)
        if cue:
            result.update(state=state, state_evidence=cue[0])
            if not reported and (cue.start() == 0 or text[:cue.start()].strip().casefold() in {"я", "а я", "но я"}):
                result["subject"] = speaker
            elif not reported:
                result["subject"] = _actor(text[:cue.start()], speaker)
            break
    if HYPOTHETICAL.search(text):
        result.update(state="hypothetical", state_evidence=HYPOTHETICAL.search(text)[0])
    elif UNCERTAIN.search(text) and result["state"] not in {"averted", "cancelled", "intended"}:
        result.update(state="uncertain", state_evidence=UNCERTAIN.search(text)[0])
    elif "?" in text and result["state"] == "completed":
        result.update(state="questioned", state_evidence="?")
    # The owner of a quotation is not necessarily the subject of its content:
    # 'Костя говорил, что Вася купил...' leaves the actor unresolved here.
    return result


def is_substantive_answer(question, answer):
    if question['author'] == answer['author'] or not 0 <= answer['time'] - question['time'] <= 180:
        return False
    if not _is_question(question["text"]) or _is_question(answer["text"]):
        return False
    if UNCERTAIN.search(answer["text"]):
        return False
    explicit = question.get("message_id") and answer.get("reply_parent_id") == question["message_id"]
    if answer.get("reply_parent_id") and not explicit:
        return False
    if question.get("thread_id") and answer.get("thread_id") and question["thread_id"] != answer["thread_id"]:
        return False
    if explicit:
        cleaned = re.sub(r'^\s*@[a-zA-Z0-9_]{1,25}\b[\s,:!-]*', '', answer['text']).strip()
        if message_kind(cleaned) != 'content' or ACK.fullmatch(cleaned):
            return False
        if re.fullmatch(
            r'(?:(?:и\s+)?(?:я|мне)\s+)?тоже\s+(?:интересно|хочу\s+(?:у)?знать|жду(?:\s+ответа)?|не\s+знаю|послушаю|подожду|думаю\s+об\s+этом)\W*'
            r'|(?:я\s+)?(?:тоже\s+)?(?:жду(?:\s+ответа)?|подожду|послушаю|постою\s+послушаю|плюсую|поддерживаю|жиза|согласен|согласна|актуально|хороший\s+вопрос|интересный\s+вопрос)\W*'
            r'|(?:кто\s+бы\s+знал|сам[аи]?\s+не\s+знаю|хз|без\s+понятия|понятия\s+не\s+имею|не\s+в\s+курсе)\W*',
            cleaned, re.I,
        ):
            return False
        return len(cleaned) >= 4
    related = bool(_terms(question["text"]) & _terms(answer["text"]))
    explanatory = re.search(r"\b(?:потому|за сч[её]т|на старте|бонус\w*|нужно|надо|можно|ответ[: ])", answer["text"], re.I)
    return bool(related and explanatory and not ACK.fullmatch(answer["text"]))


def _normalize_evidence(text: str) -> str:
    cleaned = text.casefold().replace("ё", "е")
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    cleaned = re.sub(r"^(?:[\s\"'«»„“”`….,!?:;-]|\.{2,})+", "", cleaned)
    cleaned = re.sub(r"(?:[\s\"'«»„“”`….,!?:;-]|\.{2,})+$", "", cleaned)
    return cleaned


def _evidence_matches(evidence: str, target_text: str) -> bool:
    if not evidence:
        return False
    if evidence.casefold() in target_text.casefold():
        return True
    norm_ev = _normalize_evidence(evidence)
    norm_target = _normalize_evidence(target_text)
    if len(norm_ev) >= 3 and norm_ev in norm_target:
        return True
    ev_tokens = re.findall(r"[\w]+", norm_ev)
    target_tokens = re.findall(r"[\w]+", norm_target)
    if ev_tokens and len(ev_tokens) <= len(target_tokens) and (len(ev_tokens) >= 2 or len(ev_tokens[0]) >= 4):
        width = len(ev_tokens)
        for idx in range(len(target_tokens) - width + 1):
            if target_tokens[idx:idx + width] == ev_tokens:
                return True
    return False


def normalize_links(links, messages):
    """Downgrade selector 'answer' links that lack a substantive question-answer pair.

    Preserves strict `is_substantive_answer` gating for `question_state='answered'`
    and `closed_opportunity`, while avoiding cycle aborts when the selector labels
    a verified-evidence follow-up as `kind='answer'`.
    """
    by_id = {row["sequence"]: (index, row) for index, row in enumerate(messages)}
    normalized = []
    for link in links:
        if (link.kind == "answer"
                and link.source in by_id and link.target in by_id and link.source != link.target):
            si, source = by_id[link.source]
            ti, target = by_id[link.target]
            if (si < ti and source["time"] <= target["time"]
                    and _evidence_matches(link.evidence, target["text"])
                    and not is_substantive_answer(source, target)):
                normalized.append(SceneLink(link.source, link.target, "continuation", link.evidence))
                continue
        normalized.append(link)
    return tuple(normalized)


def validate_links(links, messages):
    by_id = {row["sequence"]: (index, row) for index, row in enumerate(messages)}
    for link in links:
        if link.source not in by_id or link.target not in by_id or link.source == link.target:
            raise ValueError("scene_link_reference")
        si, source = by_id[link.source]
        ti, target = by_id[link.target]
        if si >= ti or source["time"] > target["time"]:
            raise ValueError("scene_link_order")
        if not _evidence_matches(link.evidence, target["text"]):
            raise ValueError("scene_link_evidence")
        if link.kind == "answer" and not is_substantive_answer(source, target):
            raise ValueError("scene_answer_uncertain")
        if link.kind == "cancels" and not any(p.search(target["text"]) for s, p in MODAL if s in {"cancelled", "averted"}):
            raise ValueError("scene_cancellation_uncertain")


def build_scene(messages, roles=(), links=()):
    """Keep source order and metadata; never sort by the selector's basis IDs."""
    validate_links(links, messages)
    recipients = {role.id: role for role in roles}
    entries, relations = [], []
    for index, row in enumerate(messages):
        role = recipients.get(row["sequence"])
        entry = {"id": row["sequence"], "time": datetime.fromtimestamp(row["time"], timezone.utc).isoformat(),
                 "author": {"login": row["author"], "user_id": protocol_id(row.get("user_id", ""))},
                 "recipient": {"kind": role.kind if role else "unknown",
                               "login": role.login if role else "", "user_id": protocol_id(role.user_id) if role else ""},
                 "statement": _statement(row)}
        if _is_question(row["text"]) or entry["statement"]["state"] in {"requested", "questioned"}:
            entry["question_state"] = "open"
        entries.append(entry)
        if entry["statement"]["state"] in {"averted", "cancelled"}:
            for earlier in reversed(entries[:-1]):
                source = next(item for item in messages[:index] if item["sequence"] == earlier["id"])
                if (earlier["statement"]["state"] == "intended" and source["author"] == row["author"]
                        and 0 <= row["time"] - source["time"] <= 180
                        and (_terms(source["text"]) & _terms(row["text"])
                             or re.search(r"\b(?:их|это|его|е[её])\b", row["text"], re.I))):
                    relations.append({"source": source["sequence"], "target": row["sequence"],
                                      "kind": "cancels", "evidence": row["text"][:PLAN_TEXT_LIMIT]})
                    break
        # Only explicit or substantive explanatory answers establish a local link.
        for previous in reversed(messages[:index]):
            if is_substantive_answer(previous, row):
                relations.append({"source": previous["sequence"], "target": row["sequence"], "kind": "answer",
                                  "evidence": row["text"][:PLAN_TEXT_LIMIT]})
                break
    for link in links:
        relation = dict(source=link.source, target=link.target, kind=link.kind, evidence=link.evidence)
        if not any(all(old[k] == relation[k] for k in ("source", "target", "kind")) for old in relations):
            relations.append(relation)
    for entry in entries:
        answers = [link["target"] for link in relations if link["source"] == entry["id"] and link["kind"] == "answer"]
        if answers:
            entry.update(question_state="answered", answered_by=answers)
    return {"messages": entries, "links": relations}


def closed_opportunity(plan, scene, messages):
    closed = {entry["id"] for entry in scene["messages"] if entry.get("question_state") == "answered"}
    if not closed.intersection(plan.basis):
        return False
    if plan.reason == "answer":
        return True
    by_id = {row["sequence"]: row for row in messages}
    # A fresh substantive response can be a new event. A bare acknowledgement cannot.
    return all(value in closed or ACK.fullmatch(by_id[value]["text"]) for value in plan.basis)


def _needs_neutralization(entry, basis):
    statement = entry["statement"]
    if (statement.get("attribution") == "reported" or statement.get("polarity") == "negative"
            or statement["state"] in {"denied", "averted", "cancelled"}):
        return True
    return entry["id"] in basis and (
        statement["state"] in {"intended", "requested", "questioned", "hypothetical"}
        or statement["subject"].get("kind") == "third_party")


def reconcile_plan(plan, scene, selected):
    """Neutralise unsafe selector prose before it reaches the writer."""
    from dataclasses import replace
    entries = scene["messages"]
    rows = {row["sequence"]: row for row in selected}
    addressed = [entry for entry in entries if entry["id"] in plan.basis]
    # The selected chain can qualify a basis statement even when the selector
    # omitted the later cancellation, denial or attribution from basis.
    risky = (any(_needs_neutralization(entry, plan.basis) for entry in entries)
             or any(link["kind"] in {"cancels", "reported_speech"} for link in scene["links"]))
    direct = addressed and all(entry["recipient"]["kind"] == "bot" for entry in addressed)
    personal_unknown = any(
        entry["recipient"]["kind"] != "bot" and (
            PERSONAL.search(rows[entry["id"]]["text"])
            or (entry["recipient"]["kind"] == "owner" and (
                _is_question(rows[entry["id"]]["text"]) or entry["statement"]["state"] == "requested"
            ))
        )
        for entry in addressed
    )
    stance = "direct" if direct else "observer"
    if risky or personal_unknown:
        # Do not launder a confident but unsupported interpretation into a fact.
        intent = (
            "Не отвечай за адресата и не оправдывайся. Добавь свои «5 копеек» только по общей теме. "
            "На личный или организационный вопрос без общей темы верни пустой text."
            if personal_unknown else
            "Реакция отдельного наблюдателя только на подтверждённые цитаты и стадии событий; при нехватке фактов молчать"
        )
        roles = tuple(replace(role, subject=rows[role.id]["text"][:PLAN_TEXT_LIMIT],
                              relation="Связь с исходной цитатой" if role.linked_to else "") for role in plan.source_roles)
        plan = replace(plan, intent=intent, topic=" / ".join(row["text"] for row in selected)[:PLAN_TEXT_LIMIT],
                       source_roles=roles)
    elif any(entry["statement"]["state"] == "uncertain" for entry in addressed):
        caution = " Не выдавай предположение за факт."
        plan = replace(plan, intent=plan.intent[:PLAN_TEXT_LIMIT - len(caution)].rstrip() + caution)
    return replace(plan, stance=stance)


def contradicts_scene(text, plan, scene, selected):
    """High precision publication guards supplement (not replace) AI review."""
    rows = {row["sequence"]: row for row in selected}
    entries = scene["messages"]
    # Accept observer opinions and self irony, but not an answer to someone else's
    # personal second-person question, including a later 'if you meant the owner',
    # nor a helpless 'I don't know about that, but...' filler to a streamer question.
    personal_request = any(
        entry["id"] in plan.basis and entry["recipient"]["kind"] != "bot" and (
            PERSONAL.search(rows[entry["id"]]["text"])
            or entry["recipient"]["kind"] == "owner"
        )
        for entry in entries
    )
    # A lone question supplies no evidence that its author just arrived.
    if (len(entries) == 1 and _ARRIVAL_QUESTION.match(selected[0]["text"])
            and re.search(r"\b(?:ты|вы)\s+(?:\w+\s+){0,4}" + _ARRIVAL + r"\b", text, re.I)):
        return True
    personal_possession = (r"у меня(?:-то)?\s+(?:(?:сегодня|теперь|всегда|сейчас|есть|была?|будет|тоже|ещ[её])\s+){0,3}"
                           r"(?:работ\w*|расписание|здоровье|план\w*|парень|девушка|муж|жена|дети|семья)")
    if (personal_request or plan.reason == "answer"
            or any(_is_question(rows[seq]["text"]) for seq in plan.basis)) and HELPLESS_DISCLAIMER.search(text):
        return True
    if personal_request and (
        re.search(r"\b(?:" + personal_possession + r"|мо[яё]\s+(?:работа|расписание|здоровье|парень|девушка)|я\s+(?:(?:сегодня|всегда|сейчас)\s+)?(?:работаю|играю|купил[аи]?|пойду|буду|устал[аи]?|болею|встречаюсь|обещаю)|(?:да|нет)[, ]+я)\b", text, re.I)
    ):
        return True
    if any(entry.get("question_state") == "answered" for entry in entries) and re.search(
            r"(?:учись|научись)\s+читать|(?:ты|вы)\s+(?:не чита\w*|игнорир\w*)|читай\s+чат", text, re.I):
        return True
    reported = [entry for entry in entries if entry["statement"].get("attribution") == "reported"]
    if reported and plan.target in {entry["author"]["login"] for entry in reported}:
        if re.search(r"(?:ты|тво[яиё]|тебе|сам себе|а куртку)\b.*(?:жалел|придир|считал|говорил|эконом|ошибк)|(?:а куртку жалел)", text, re.I):
            return True
    modal = [entry for entry in entries if entry["statement"]["state"] in {"intended", "averted", "cancelled"}]
    completed = re.search(r"\b(?:купил[аи]?|забрал[аи]?|покупк\w*)\b", text, re.I)
    if modal and completed and not re.search(r"(?:не|чуть не|хотел)\s*$", text[:completed.start()], re.I):
        # A completed purchase elsewhere does not prove the intended subtype.
        intended_terms = set().union(*(_terms(rows[entry["id"]]["text"]) for entry in modal))
        if _terms(text) & intended_terms:
            return True
    return False
