"""Read-only AI comparisons with immutable drafts and exact model IDs."""

import http.client
import json
from http_transport import read_json
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

from ai_client import (AI_REQUEST_TIMEOUT_SECONDS, build_messages, clean_question, clean_text,
                       http_error_detail, redact_secret, send_messages)
from configuration import normalize
from local_context import LocalBundle, LocalSnapshot, prepare_context
from memory import context_for, load_memory
from paths import resource_path
from profiles import REWARD_BLOCKED_REFUSAL, profile_for, prompt_for, reward_is_blocked, validate_profiles
from privacy import check_question
from viewer_recognition import related_context
from reply_rules import ANSWER_MAX_CHARS, QUESTION_MAX_CHARS, upgrade_generated_prompt
from safety import SafetyBlocked, SafetyReview, review_candidate, describe_review, validate_publication
from safety_settings import PolicyStore, current_policy, policy_scope, policy_binding
from privacy import PrivacyViolation, PrivacyAnalysisLimit, PrivacyCheckError


@dataclass(frozen=True)
class Credentials:
    base_url: str
    api_key: str = field(repr=False)

    def config(self):
        return {"AI_CHAT_URL": self.base_url + "/chat/completions", "AI_API_KEY": self.api_key}


def credentials(base_url: str, entered_key: str, saved_key: str = "") -> Credentials:
    return Credentials(normalize("AI_BASE_URL", base_url),
                       normalize("AI_API_KEY", entered_key.strip() or saved_key))


@dataclass(frozen=True)
class Model:
    id: str
    available: bool | None = None


def fetch_models(auth: Credentials) -> tuple[Model, ...]:
    """OpenAI-compatible GET /models, authenticated with the current key.

    Do not infer key access from a public website or a configured fallback list.
    Standard responses only carry IDs; optional access flags are respected.
    """
    request = urllib.request.Request(auth.base_url + "/models", headers={
        "Authorization": "Bearer " + auth.api_key, "Accept": "application/json",
    })
    try:
        with urllib.request.urlopen(request, timeout=AI_REQUEST_TIMEOUT_SECONDS) as response:
            payload = read_json(response, 4 * 1024 * 1024)
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"Каталог: HTTP {exc.code}{http_error_detail(exc, auth.api_key)}") from None
    except (OSError, http.client.HTTPException):
        raise RuntimeError("Каталог недоступен: ошибка сети или таймаут (20 с).") from None
    except ValueError:
        raise RuntimeError("Каталог вернул некорректный JSON.") from None
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
        raise ValueError("Каталог: ожидается JSON со списком data и ID моделей.")
    models = {}
    for row in payload["data"]:
        if not isinstance(row, dict) or not isinstance(row.get("id"), str):
            raise ValueError("Каталог содержит модель без строкового ID.")
        model_id = normalize("AI_MODEL", row["id"])
        if model_id != row["id"] or auth.api_key in model_id:
            raise ValueError("Каталог содержит некорректный ID модели.")
        flags = [row.get(name) for name in ("available", "accessible", "enabled", "is_available", "allowed")]
        available = False if any(flag is False for flag in flags) else (
            True if any(flag is True for flag in flags) else None)
        if row.get("disabled") is True or row.get("status") in ("unavailable", "disabled", "inaccessible"):
            available = False
        permissions = row.get("permission")
        if isinstance(permissions, list) and permissions and all(
                isinstance(p, dict) and p.get("allow_view") is False for p in permissions):
            available = False
        models[model_id] = Model(model_id, available)
    return tuple(sorted(models.values(), key=lambda model: model.id.casefold()))


def read_test_memory(root: Path) -> dict:
    # Same template as the bot, but testing must never create or update memory.
    path = root / "memory.json"
    if not path.exists():
        path = root / "memory.example.json"
        if not path.exists():
            path = resource_path("memory.example.json")
    return load_memory(path)


@dataclass(frozen=True)
class TestSnapshot:
    auth: Credentials = field(repr=False)
    models: tuple[str, ...]
    messages: tuple[tuple[str, str], ...] = field(repr=False)
    context: str
    policy: object = field(default_factory=current_policy)
    policy_store: object = field(default_factory=lambda: policy_binding()[0], repr=False)
    local_bundle: LocalBundle | None = field(default=None, repr=False)


def _synthetic_dialogue(text, api_key):
    """Accept only quoted viewer/bot turns. Check the original before cropping."""
    if not text.strip():
        return []
    check_question(text)
    turns = []
    for line in text.splitlines()[-20:]:
        speaker, separator, body = line.partition(":")
        speaker = speaker.strip().casefold()
        if not separator or speaker not in ("зритель", "бот"):
            body, speaker = line, "зритель"
        check_question(body)
        assistant = speaker == "бот"
        body = clean_text(redact_secret(body, api_key), ANSWER_MAX_CHARS if assistant else QUESTION_MAX_CHARS)
        if body:
            check_question(body)
            turns.append(("assistant" if assistant else "user", body))
    return turns


def _knowledge_description(bundle):
    if bundle and bundle.error:
        return "не применены. " + bundle.error
    if not bundle or not bundle.has_context:
        return "не применены"
    parts = []
    if bundle.direct:
        parts.append("напрямую: " + ", ".join(card.name for card in bundle.direct))
    if bundle.creative:
        parts.append("творческие кандидаты: " + ", ".join(card.name for card in bundle.creative))
    return "\n".join(parts)


def make_snapshot(auth: Credentials, models: list[str], question: str, prompt: str,
                  sender: str, login: str = "", profile: dict | None = None,
                  memory_data: dict | None = None, profiles: list[dict] | None = None, *,
                  local_context: LocalSnapshot | None = None, recent_context: str = "") -> TestSnapshot:
    model_ids = tuple(dict.fromkeys(normalize("AI_MODEL", model) for model in models))
    if not model_ids:
        raise ValueError("Выберите модель или добавьте её ID вручную.")
    if any(auth.api_key in model for model in model_ids):
        raise ValueError("В поле ID модели указан API-ключ.")
    check_question(question)
    question = clean_question(question)
    if not question:
        raise ValueError("Введите пробный вопрос.")
    prompt = upgrade_generated_prompt(prompt.strip())
    if len(prompt) > 20000:
        raise ValueError("Общий промпт должен содержать не более 20 000 символов.")
    personal, user_id, sender_profile = "", "", None
    sender_note = ""
    rows = validate_profiles(profiles or [], allow_empty_prompt=True)
    if sender == "profile":
        if profile is None:
            raise ValueError("Выберите зрителя из вкладки «Зрители».")
        # A draft can have an empty instruction; testing then applies none.
        # Saving profiles continues to use the strict validation by default.
        selected = validate_profiles([profile], allow_empty_prompt=True)[0]
        login, user_id = selected["login"], selected["user_id"]
        index = next((i for i, row in enumerate(rows) if
                      (user_id and row["user_id"] == user_id) or
                      (not user_id and not row["user_id"] and row["login"] == login)), None)
        if index is None:
            index = len(rows)
            rows.append(selected)
        else:
            rows[index] = selected
        rows = validate_profiles(rows, allow_empty_prompt=True)
        sender_profile = rows[index]
        personal = prompt_for(rows, login, user_id)
    elif sender == "viewer":
        login = normalize("TWITCH_CHANNEL", login) if login.strip() else "test_viewer"
        sender_profile = profile_for(rows, login)
        personal = prompt_for(rows, login)
        if sender_profile:
            sender_note = f"Профиль найден по логину @{login}."
            if not sender_profile["enabled"]:
                sender_note += " Профиль отключён."
        elif any(row["login"] == login and row["user_id"] for row in rows):
            sender_note = f"Для @{login} нужен Twitch ID. Выберите «Зритель из профилей»."
    elif sender == "owner":
        # This is an explicit role, including when no channel/login is configured.
        login = normalize("TWITCH_CHANNEL", login) if login.strip() else ""
    else:
        raise ValueError("Неизвестный отправитель теста.")
    if sender != "owner" and reward_is_blocked(rows, login, user_id):
        raise ValueError(REWARD_BLOCKED_REFUSAL)
    related = related_context(rows, question, memory_data, sender_profile=sender_profile)
    dialogue = _synthetic_dialogue(recent_context, auth.api_key)
    bundle = None
    if local_context is not None:
        scene = "\n".join([text for _, text in dialogue] + [question])
        bundle = prepare_context(None, scene, snapshot=local_context, preview=True)
    messages = build_messages({"AI_PROMPT": prompt}, login, question, memory_data,
                              user_id, personal_prompt=personal,
                              sender_role="owner" if sender == "owner" else "viewer",
                              viewer_context=related.prompt, local_bundle=bundle)
    author = "Владелец канала" if sender == "owner" else "Зритель"
    messages[-1:-1] = [{"role": role, "content": text if role == "assistant"
                        else f"{author} {login} спрашивает: {text}"} for role, text in dialogue]
    transcript = "\n".join(("Бот: " if role == "assistant" else "Зритель: ") + text
                           for role, text in dialogue)
    # Derive the displayed context from exactly the messages sent to every model.
    note_text = context_for(memory_data, login, user_id) if memory_data is not None else ""
    channel_notes, viewer_notes = "не применены", "не применены"
    if note_text:
        content = json.loads(note_text.split(": ", 1)[1])
        def describe(value):
            return clean_text(redact_secret(json.dumps(value, ensure_ascii=False), auth.api_key), 350)
        if any(content["Стример и канал"].values()):
            channel_notes = describe(content["Стример и канал"])
        if "зритель" in content:
            viewer_notes = describe(content["зритель"])
    context = "\n".join((
        "Общий промпт: " + (clean_text(redact_secret(prompt, auth.api_key), 220) if prompt else "пустой"),
        "Личная инструкция: " + (clean_text(redact_secret(personal, auth.api_key), 220) if personal else "не применяется")
        + ("\n" + sender_note if sender_note else ""),
        "Знания канала: " + _knowledge_description(bundle),
        "Синтетический диалог: " + ("\n" + transcript if transcript else "не задан"),
        "Заметки о канале: " + channel_notes,
        "Заметки о зрителе: " + viewer_notes,
        "Распознанные зрители и применённые профили:\n" + ("\n".join(
            clean_text(redact_secret(line, auth.api_key), 600) for line in related.diagnostics)
            if related.diagnostics else "Упоминаний зрителей с профилями не найдено."),
        "История реальных разговоров недоступна и не учитывалась.",
        "Защита личных данных: обязательна для всех моделей.",
        f"Вопрос ограничен {QUESTION_MAX_CHARS} символами, ответ — {ANSWER_MAX_CHARS}, как у бота.",
    ))
    outbound = tuple((m["role"], redact_secret(m["content"], auth.api_key)) for m in messages)
    return TestSnapshot(auth, model_ids, outbound, redact_secret(context, auth.api_key), local_bundle=bundle)


@dataclass(frozen=True)
class Result:
    model: str
    seconds: float
    answer: str = ""
    error: str = ""
    safety_status: str = ""
    safety_reasons: tuple[str, ...] = ()


def test_model(snapshot: TestSnapshot, model: str, *, cancelled=lambda: False) -> Result:
    with policy_scope(snapshot.policy_store, snapshot.policy):
        return _test_model(snapshot, model, cancelled=cancelled)


def _test_model(snapshot: TestSnapshot, model: str, *, cancelled=lambda: False) -> Result:
    started = time.monotonic()
    try:
        if cancelled():
            return Result(model, 0, error="Проверка отменена.", safety_status="cancelled")
        answer = send_messages(snapshot.auth.config(), model,
                               [{"role": role, "content": content} for role, content in snapshot.messages],
                               local_bundle=snapshot.local_bundle)
        review = review_candidate(snapshot.auth.config(), model, answer, kind="testing",
                                  context=snapshot.messages[-1][1], limit=ANSWER_MAX_CHARS,
                                  cancelled=cancelled)
        if not review.allowed:
            return Result(model, time.monotonic() - started, error=describe_review(review),
                          safety_status=review.status, safety_reasons=review.reasons)
        validate_publication(answer, review, limit=ANSWER_MAX_CHARS)
        return Result(model, time.monotonic() - started,
                      answer=redact_secret(answer, snapshot.auth.api_key), safety_status="allowed")
    except (SafetyBlocked, PrivacyViolation, PrivacyAnalysisLimit, PrivacyCheckError) as exc:
        reasons = exc.review.reasons if isinstance(exc, SafetyBlocked) else ("privacy_blocked",)
        if isinstance(exc, (PrivacyAnalysisLimit, PrivacyCheckError)):
            reasons = (exc.code,)
        review = exc.review if isinstance(exc, SafetyBlocked) else SafetyReview('blocked', '', reasons)
        if isinstance(exc, (PrivacyAnalysisLimit, PrivacyCheckError)):
            review = SafetyReview('error', '', reasons)
        return Result(model, time.monotonic() - started, error=describe_review(review),
                      safety_status=review.status, safety_reasons=reasons)
    except Exception as exc:
        error = redact_secret(str(exc), snapshot.auth.api_key)
        return Result(model, time.monotonic() - started, error=clean_text(error, 500) or "Ошибка AI API")
