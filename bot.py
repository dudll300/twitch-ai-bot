"""Small Twitch IRC bot for an OpenAI-compatible chat API (Python 3.10+)."""

from runtime_events import emit_ui

import asyncio
import json
import os
import re
import ssl
import time
# Kept as a shared module reference for existing network test hooks.
import urllib.request
from collections import deque
from dataclasses import dataclass, field, replace
from threading import Event

from configuration import AI_MODEL, AI_FALLBACK_MODELS, SYSTEM_PROMPT, DEFAULTS, FIELDS, normalize, read_config

from ai_client import (AI_REQUEST_TIMEOUT_SECONDS, TemporaryAIError, call_ai, clean_question,
                       clean_text, is_local_service_output, redact_secret)

from autonomous import Autonomous
from bounded_work import BoundedWorkers
from local_context import LocalContextManager, LocalReply, LocalResultError, prepare_context
from reply_rules import CHAT_MAX_CHARS
from memory import ensure_local_memory, load_memory
from message_history import HistoryReadError, MessageHistory
from recent_context import for_reward, references_public_reply
from profiles import REWARD_BLOCKED_REFUSAL, load_profiles, profile_for, prompt_for, reward_is_blocked
from privacy import FragmentGuard, PRIVACY_REFUSAL, PrivacyViolation, PrivacyAnalysisLimit, PrivacyCheckError, check_question, safe_history_text, unsafe_question
from irc import moderation_event, parse_irc, pong_payload
from safety import (SAFETY_REFUSAL, SafetyBlocked, SafetyReview, check_candidate_source,
                    local_review, validate_publication, publication_guard)
from safety_settings import PolicyStore, policy_scope, current_policy, policy_binding
from viewer_recognition import related_context
from paths import data_dir
from participation import RequestCancelled
from rewards import REDEMPTION_CACHE_LIMIT, RewardListener, fetch_channel_info, retry_delay, twitch_call
from twitch_auth import get_access_token


ROOT = data_dir()
AI_PRIMARY_FAILURE_LIMIT = 3
AI_PRIMARY_COOLDOWN_SECONDS = 5 * 60
REWARD_TOTAL_TIMEOUT_SECONDS = 35
MAX_QUEUED_QUESTIONS = 10
MAX_HISTORY_VIEWERS = 1000
SERVICE_NOTICES = frozenset({PRIVACY_REFUSAL, REWARD_BLOCKED_REFUSAL, SAFETY_REFUSAL,
    "сейчас не получается ответить, попробуй позже.",
    "очередь переполнена, сообщи владельцу канала о возврате баллов."})
NEGATIVE_NOTICE_IDS = frozenset({
    "msg_banned", "msg_bad_characters", "msg_channel_blocked", "msg_channel_suspended",
    "msg_duplicate", "msg_emoteonly", "msg_facebook", "msg_followersonly",
    "msg_followersonly_followed", "msg_followersonly_zero", "msg_r9k", "msg_ratelimit",
    "msg_rejected", "msg_rejected_mandatory", "msg_requires_verified_phone_number",
    "msg_room_not_found", "msg_slowmode", "msg_subsonly", "msg_timedout",
    "msg_verified_email", "no_permission", "unrecognized_cmd",
})
CHAT_JOIN_TIMEOUT_SECONDS = 15.0
IRC_WRITE_TIMEOUT = 10.0
IRC_PING_INTERVAL = 240.0
IRC_PONG_TIMEOUT = 30.0
IRC_IDLE_TIMEOUT = 360.0
_REWARD_WORKERS = BoundedWorkers("reward-generation", 3)


def config() -> dict[str, str]:
    # Saved form values take precedence over inherited shell variables.
    values = {**DEFAULTS, **os.environ, **read_config(ROOT / ".env")}
    result = {name: normalize(name, values.get(name, "")) for name, _ in FIELDS}
    prompt_path = ROOT / "prompt.txt"
    result["AI_PROMPT"] = prompt_path.read_text(encoding="utf-8-sig").strip() if prompt_path.exists() else SYSTEM_PROMPT
    if len(result["AI_PROMPT"]) > 20000:
        raise ValueError("Промпт должен содержать не более 20000 символов.")
    result["AI_CHAT_URL"] = result["AI_BASE_URL"] + "/chat/completions"
    return result


def irc_command(line: str) -> str:
    message = parse_irc(line)
    return message.command if message is not None else ""


class AIModelRouter:
    def __init__(self, profiles: list[dict] | None = None, local_context=None):
        self.profiles = profiles or []
        self.local_context = local_context
        self.primary_failures = 0
        self.primary_disabled_until = 0.0
        self.last_model = ""

    def ask(self, cfg: dict[str, str], user: str, question: str,
            memory_data: dict | None = None, user_id: str = "",
            history: tuple[tuple[str, str], ...] = (), *, allow_creative=True, on_answer=None,
            recent_context=(), history_times=(), history_recipients=(), cancelled=None, deadline=None) -> str:
        if deadline is None:
            deadline = time.monotonic() + REWARD_TOTAL_TIMEOUT_SECONDS
        if cancelled is not None and cancelled():
            raise RequestCancelled()
        check_question(question)
        self.last_model = ""
        bundle = None
        if self.local_context is not None:
            text = "\n".join(part for pair in history[-10:] for part in pair) + "\n" + clean_question(question)
            bundle = prepare_context(self.local_context, text, creative=allow_creative)
        try:
            answer = self._ask_models(cfg, user, question, memory_data, user_id, history, bundle,
                                      reject_local_service=not allow_creative,
                                      recent_context=recent_context, history_times=history_times,
                                      history_recipients=history_recipients, cancelled=cancelled, deadline=deadline)
            if not allow_creative and is_local_service_output(answer):
                raise LocalResultError("Некорректный обычный ответ после отмены локальной отсылки.")
            if cancelled is not None and cancelled():
                raise RequestCancelled()
            if on_answer is not None:
                on_answer(answer, self.last_model)
            return answer
        except LocalResultError:
            if not allow_creative or bundle is None or not bundle.has_context:
                raise
            print("Локальный контекст: некорректный результат; повторяю ответ без творческой отсылки.", flush=True)
            return self.ask(cfg, user, question, memory_data, user_id, history,
                            allow_creative=False, on_answer=on_answer,
                            recent_context=recent_context, history_times=history_times,
                            history_recipients=history_recipients, cancelled=cancelled, deadline=deadline)

    def _ask_models(self, cfg, user, question, memory_data, user_id, history, local_bundle,
                    *, deadline, reject_local_service=False, recent_context=(), history_times=(), history_recipients=(), cancelled=None):
        def remaining_budget():
            if cancelled is not None and cancelled():
                raise RequestCancelled()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RuntimeError("Истекло время генерации ответа на награду.")
            return min(AI_REQUEST_TIMEOUT_SECONDS, remaining)

        primary = cfg["AI_MODEL"]
        backups = tuple(dict.fromkeys(name.strip() for name in cfg.get("AI_FALLBACK_MODELS", "").split(",")
                                      if name.strip() and name.strip() != primary))
        models = backups
        if not models or time.monotonic() >= self.primary_disabled_until:
            models = (primary,) + models
        personal_prompt = prompt_for(self.profiles, user, user_id)
        public_reference = references_public_reply(question)
        context_profiles = self.profiles
        if public_reference:
            sender = profile_for(self.profiles, user, user_id)
            context_profiles = [sender] if sender is not None else []
        context = related_context(context_profiles, clean_question(question), memory_data,
                                  sender_profile=profile_for(self.profiles, user, user_id))
        last_error = None
        for model in models:
            # Check again at the HTTP boundary after prompt preparation.
            remaining_budget()
            try:
                kwargs = {"model": model, "history": history, "before_request": remaining_budget}
                if recent_context:
                    kwargs["recent_context"] = recent_context
                if history_times:
                    kwargs["history_times"] = history_times
                if history_recipients:
                    kwargs['history_recipients'] = history_recipients
                if personal_prompt:
                    kwargs["personal_prompt"] = personal_prompt
                if context.prompt:
                    kwargs["viewer_context"] = context.prompt
                if local_bundle is not None and local_bundle.has_context:
                    kwargs["local_bundle"] = local_bundle
                if reject_local_service:
                    kwargs["reject_local_service"] = True
                answer = call_ai(cfg, user, question, memory_data, user_id, **kwargs)
            except TemporaryAIError as exc:
                last_error = exc
                if model == primary:
                    self.primary_failures += 1
                    if self.primary_failures >= AI_PRIMARY_FAILURE_LIMIT and backups:
                        self.primary_disabled_until = time.monotonic() + AI_PRIMARY_COOLDOWN_SECONDS
                        print(f"Основная модель {primary} отключена на 5 минут: {exc}", flush=True)
                print(f"Модель {model} недоступна: {exc}", flush=True)
                continue
            except Exception:
                if model == primary:
                    self.primary_failures = 0
                raise
            remaining_budget()
            if model == primary:
                self.primary_failures = 0
                self.primary_disabled_until = 0.0
            self.last_model = model
            return answer
        if last_error is not None:
            remaining_budget()
            raise last_error
        raise RuntimeError("Нет доступных AI-моделей")


@dataclass
class RewardDelivery:
    login: str
    user_id: str
    cancel: Event = field(default_factory=Event)
    record_id: str | None = None
    source_message_ids: set[str] = field(default_factory=set)
    write_started: bool = False
    delivery_status: str = ""
    source_people: set[tuple[str, str]] = field(default_factory=set)
    source_records: set[str] = field(default_factory=set)
    disputed_records: set[str] = field(default_factory=set)
    pending_events: list = field(default_factory=list)
    loading: bool = False

    def moderate(self, event):
        if (event.affects({"author": self.login, "user_id": self.user_id})
                or event.kind == "message" and event.message_id in self.source_message_ids
                or event.kind == "user" and any(event.affects({"author": name, "user_id": uid})
                                                for name, uid in self.source_people)):
            self.cancel.set()
        elif self.loading:
            # Replay events received between the first RAM snapshot and both
            # journal reads, after worker-local identities have been installed.
            if len(self.pending_events) >= 256:
                self.cancel.set()
            else:
                self.pending_events.append(event)


@dataclass
class SendAttempt:
    started: float
    record_id: str | None
    owner: object = None
    reward_key: str = ""


class Bot:
    def __init__(self, cfg: dict[str, str]):
        self.cfg = cfg
        self.safety_store = PolicyStore(ROOT)
        self.memory = load_memory(ensure_local_memory(ROOT / "memory.json"))
        self.last_sent = 0.0
        self._say_lock = asyncio.Lock()
        self.local_context = LocalContextManager(ROOT, emit=self.local_event)
        self.ai_router = AIModelRouter(load_profiles(ROOT / "profiles.json"), self.local_context)
        self.histories: dict[str, deque[tuple[str, str]]] = {}
        self.history_times: dict[str, deque[float]] = {}
        self.history_recipients: dict[str, deque[str]] = {}
        self._history_ids = {}
        self.fragments = FragmentGuard()
        self.history = MessageHistory(ROOT, secrets=(cfg.get("AI_API_KEY", ""),))
        self._paid_busy = False
        self._stop_requested = False
        self._stop_loop = None
        self._stop_event: asyncio.Event | None = None
        self._starting = None
        self._chat_ready: asyncio.Event | None = None
        self._recent_sends: deque[SendAttempt] = deque(maxlen=32)
        self.history.recover_rewards()
        self.autonomous = Autonomous(cfg, ROOT, profiles=self.ai_router.profiles, memory_data=self.memory,
                                     local_manager=self.local_context, history_store=self.history,
                                     fragment_guard=self.fragments)
        try:
            recent = self.history.recent_redemption_ids(REDEMPTION_CACHE_LIMIT)
        except (HistoryReadError, OSError):
            print("История недоступна. Проверка повторных наград действует только с этого запуска.", flush=True)
            recent = []
        self.seen_redemptions: set[str] = set(recent)
        self.deliveries: dict[str, RewardDelivery] = {}
        self.recent_redemptions: deque[str] = deque(recent)

    def request_stop(self) -> None:
        self._stop_requested = True
        loop, event = self._stop_loop, self._stop_event
        def stop():
            event.set()
            # During login and JOIN the regular stop watcher is not running yet.
            if self._starting is not None:
                self._starting.cancel()
        if loop is not None and event is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(stop)
            except RuntimeError:
                pass

    @staticmethod
    async def _drain_chat(writer):
        try:
            await asyncio.wait_for(writer.drain(), IRC_WRITE_TIMEOUT)
        except asyncio.TimeoutError:
            writer.close()
            raise

    async def send(self, writer: asyncio.StreamWriter, line: str) -> None:
        writer.write((line + "\r\n").encode("utf-8"))
        await self._drain_chat(writer)

    def local_event(self, event):
        text = event.get("message", "")
        if event.get("card_ids"):
            text += " Карточки: " + ", ".join(event["card_ids"])
        print("Локальный контекст: " + clean_text(redact_secret(text, self.cfg.get("AI_API_KEY", "")), 300), flush=True)

    def _track_send(self, delivery=None, pending=None):
        if not hasattr(self, "_recent_sends"):
            return
        owner = None
        record_id = None
        key = ""
        if delivery is not None:
            owner, record_id = delivery, delivery.record_id
            key = delivery.user_id or "login:" + delivery.login.casefold()
        elif pending is not None:
            owner = pending.request_trace
            record_id = pending.history_ref[0] if pending.history_ref else None
        # Include service notices as anonymous candidates. Their rejection
        # cannot safely be attributed to an earlier paid reply.
        self._recent_sends.append(SendAttempt(time.monotonic(), record_id, owner, key))

    def _forget_send(self, attempt):
        rid, key = attempt.record_id, attempt.reward_key
        ids = self._history_ids.get(key, ())
        if rid in ids:
            index = list(ids).index(rid)
            for mapping in (self.histories, self.history_times, self.history_recipients, self._history_ids):
                del mapping[key][index]
                if not mapping[key]:
                    del mapping[key]
            emit_ui("reply", state="revoked", record_id=rid)
        self.autonomous.forget_reply(rid)
        for delivery in self.deliveries.values():
            if rid in delivery.source_records:
                delivery.cancel.set()
            elif delivery.loading:
                # The pending read may include this publication or an unrelated one.
                delivery.disputed_records.add(rid)

    async def _reject_send(self, msg_id):
        now = time.monotonic()
        while self._recent_sends and now - self._recent_sends[0].started > 10:
            self._recent_sends.popleft()
        if not self._recent_sends:
            return
        ambiguous = len(self._recent_sends) > 1
        status = "delivery_unknown" if ambiguous else "send_error"
        reason = (f"Twitch отклонил одно из нескольких сообщений ({msg_id}). Нужна ручная сверка."
                  if ambiguous else f"Twitch отклонил отправку ({msg_id}).")
        records = []
        for attempt in self._recent_sends:
            if attempt.owner is not None:
                attempt.owner.delivery_status = status
            if attempt.record_id:
                self._forget_send(attempt)
                records.append(attempt.record_id)
        if not ambiguous:
            self._recent_sends.clear()
        for rid in records:
            await self.history_update(rid, status, reason=reason)

    async def say(self, writer: asyncio.StreamWriter, message: str, *,
                  local_bundle=None, creative_card_id=None, approval=None, delivery=None) -> None:
        target_match = re.match(r"^@([a-z0-9_]{1,25}) ", message)
        target = target_match[1] if target_match else ""
        body = message[len(target) + 2:] if target else message
        service_notice = approval is None and target and body in SERVICE_NOTICES
        async with self._say_lock:
            chat_ready = getattr(self, "_chat_ready", None)
            if chat_ready is not None and not chat_ready.is_set():
                try:
                    await asyncio.wait_for(chat_ready.wait(), timeout=CHAT_JOIN_TIMEOUT_SECONDS)
                except (TimeoutError, asyncio.TimeoutError):
                    raise RuntimeError("Twitch IRC не подтвердил вход в канал.") from None
            wait = 1.6 - (time.monotonic() - self.last_sent)
            if wait > 0:
                await asyncio.sleep(wait)
            if delivery is not None and delivery.cancel.is_set():
                raise RequestCancelled(code='moderation_cancelled')
            if service_notice:
                approval = SafetyReview("allowed", message, policy_version=policy_binding()[0].snapshot().version)
            lease = None
            try:
                with publication_guard(message, approval, limit=CHAT_MAX_CHARS, target=target):
                    if creative_card_id is not None:
                        lease = self.local_context.reserve_publish(local_bundle, creative_card_id)
                        if lease is None:
                            raise LocalResultError("Локальная отсылка отменена: карточки или лимиты изменились.")
                    if delivery is not None:
                        delivery.write_started = True
                    self._track_send(None if service_notice else delivery)
                    writer.write((f"PRIVMSG #{self.cfg['TWITCH_CHANNEL']} :{message}\r\n").encode("utf-8"))
                await self._drain_chat(writer)
            except BaseException:
                if lease is not None:
                    self.local_context.complete_publish(lease, success=False)
                raise
            if lease is not None:
                self.local_context.complete_publish(lease, success=True)
            self.last_sent = time.monotonic()

    async def say_autonomous(self, writer, message, valid, reserve, *,
                             local_bundle=None, creative_card_id=None, approval=None, pending=None):
        # Never hold the paid-send lock or wait for a paid request / rate-limit slot.
        # No await between the last guard and write: a redemption cannot interleave.
        chat_ready = getattr(self, "_chat_ready", None)
        if chat_ready is not None and not chat_ready.is_set():
            return False
        if not valid() or self._say_lock.locked() or time.monotonic() - self.last_sent < 1.6:
            return False
        target_match = re.match(r"^@([a-z0-9_]{1,25}) ", message)
        lease = None
        try:
            with publication_guard(message, approval, target=target_match[1] if target_match else ""):
                if creative_card_id is not None:
                    lease = self.local_context.reserve_publish(local_bundle, creative_card_id)
                    if lease is None:
                        return False
                reserve()
                self._track_send(pending=pending)
                writer.write((f"PRIVMSG #{self.cfg['TWITCH_CHANNEL']} :{message}\r\n").encode("utf-8"))
                self.last_sent = time.monotonic()
            await self._drain_chat(writer)
        except BaseException:
            if lease is not None:
                self.local_context.complete_publish(lease, success=False)
            raise
        if lease is not None:
            self.local_context.complete_publish(lease, success=True)
        return True

    async def safety_decision(self, record_id, review):
        journal = getattr(self, "history", None)
        if journal is not None:
            await asyncio.to_thread(journal.safety_event, "reward", review, record_id=record_id)

    async def history_add(self, status, **values):
        journal = getattr(self, "history", None)
        if journal is None:
            return None
        return await asyncio.to_thread(journal.add, "reward", status,
                                       channel=self.cfg.get("TWITCH_CHANNEL", ""), **values)

    async def history_update(self, record_id, status, **values):
        journal = getattr(self, "history", None)
        if journal is not None:
            saved = await asyncio.to_thread(journal.update, record_id, status, **values)
            if (not saved and record_id and isinstance(journal, MessageHistory)
                    and status in ("cancelled", "sent", "send_error", "delivery_unknown", "error")):
                try:
                    await asyncio.to_thread(journal.defer_reward, self.cfg.get("TWITCH_CHANNEL", ""),
                                            "", record_id, status)
                except OSError:
                    print("История недоступна. Сверьте доставку и возвраты в Twitch вручную.", flush=True)

    def refusal_for(self, user, user_id, question):
        profiles = getattr(self.ai_router, "profiles", [])
        if not isinstance(profiles, (list, tuple)):
            profiles = []
        if reward_is_blocked(profiles, user, user_id):
            return REWARD_BLOCKED_REFUSAL, "Запросы через награду запрещены для зрителя."
        fragments = getattr(self, "fragments", None)
        try:
            if unsafe_question(question) or (fragments is not None and fragments.check(question, user_id, "reward-input")):
                return PRIVACY_REFUSAL, "Защита личных данных."
        except PrivacyAnalysisLimit:
            return SAFETY_REFUSAL, 'privacy_analysis_limit'
        return None

    async def refuse(self, writer, user, user_id, question, notice, reason, record_id=None, *,
                     redemption_id="", record_safety=True, status="rejected", delivery=None):
        if reason == 'privacy_analysis_limit':
            status = 'error'
        if record_id is None:
            record_id = await self.history_add(status, viewer=user, viewer_id=user_id, redemption_id=redemption_id,
                question=safe_history_text(question), answer=notice, action="refusal", reason=reason)
        else:
            await self.history_update(record_id, status, answer=notice, action="refusal", reason=reason)
        if notice == PRIVACY_REFUSAL and record_safety:
            await self.safety_decision(record_id, SafetyReview("blocked", "", ("privacy_blocked",), stage="question"))
        elif reason == 'privacy_analysis_limit' and record_safety:
            status = 'error'
            await self.safety_decision(record_id, SafetyReview('error', '', (reason,), stage='question'))
            await self.history_update(record_id, 'error', answer='', context=None, reason=reason)
        text = clean_text(f"@{user} {notice}", CHAT_MAX_CHARS)
        try:
            await self.say(writer, text, delivery=delivery)
            await self.history_update(record_id, status, sent_text=text)
        except asyncio.CancelledError:
            await self.history_update(record_id, "cancelled", reason="Отправка отказа отменена.")
            raise
        except Exception:
            await self.history_update(record_id, "send_error", reason="Не удалось передать отказ Twitch.")
        return record_id

    async def worker(self, writer: asyncio.StreamWriter, queue: asyncio.Queue) -> None:
        while True:
            user, user_id, question, redemption_id = await queue.get()
            emit_ui("queue", size=queue.qsize(), phase="started")
            self._paid_busy = True
            record_id = None
            recorded_review = None
            deliveries = getattr(self, 'deliveries', {})
            delivery = deliveries.get(redemption_id) or RewardDelivery(user, user_id)
            record_id = delivery.record_id
            cancel = delivery.cancel
            sent_answer = None
            sending_answer = False
            abandoned = Event()
            scope = policy_scope(getattr(self, "safety_store", PolicyStore(ROOT)))
            scope.__enter__()
            try:
                if cancel.is_set():
                    if record_id is not None:
                        await self.history_update(record_id, 'cancelled', reason='moderation_cancelled')
                    else:
                        record_id = await self.history_add('cancelled', viewer=user, viewer_id=user_id,
                                                           redemption_id=redemption_id, reason='moderation_cancelled')
                    continue
                refusal = self.refusal_for(user, user_id, question)
                if refusal:
                    record_id = await self.refuse(writer, user, user_id, question, *refusal,
                                                  record_id=record_id, redemption_id=redemption_id, delivery=delivery)
                    continue
                if record_id is None:
                    record_id = await self.history_add("generating", viewer=user, viewer_id=user_id,
                                                       question=question, redemption_id=redemption_id)
                else:
                    await self.history_update(record_id, "generating")
                if current_policy().error:
                    raise SafetyBlocked(SafetyReview('error', '', ('settings_invalid',), stage='question'))
                observed = False
                def generated(answer, model):
                    nonlocal observed
                    self.history.update(record_id, "generated", model=model)
                    observed = True
                async def ask(*, allow_creative=True):
                    nonlocal observed
                    observed = False
                    kwargs = {} if allow_creative else {"allow_creative": False}
                    if getattr(self, "history", None) is not None and isinstance(self.ai_router, AIModelRouter):
                        kwargs["on_answer"] = generated
                    if isinstance(self.ai_router, AIModelRouter):
                        kwargs["cancelled"] = lambda: cancel.is_set() or abandoned.is_set()
                        kwargs["deadline"] = deadline
                        if recent:
                            kwargs['recent_context'] = recent
                        if history_times:
                            kwargs['history_times'] = history_times
                        if history_recipients:
                            kwargs['history_recipients'] = history_recipients
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise RuntimeError("Истекло время генерации ответа на награду.")
                    future = _REWARD_WORKERS.submit(
                        self.ai_router.ask, self.cfg, user, question, self.memory, user_id, history, **kwargs)
                    try:
                        result = await asyncio.wait_for(asyncio.wrap_future(future), remaining)
                    except (asyncio.TimeoutError, asyncio.CancelledError):
                        abandoned.set()
                        raise
                    if not observed:
                        await self.history_update(record_id, "generated",
                            model=getattr(self.ai_router, "last_model", "") or self.cfg.get("AI_MODEL", ""))
                    return result
                key = user_id or "login:" + user.casefold()
                history = tuple(self.histories.get(key, ()))
                if not hasattr(self, "history_times"):
                    self.history_times = {}
                history_times = tuple(self.history_times.get(key, ()))
                delivery.loading = True
                delivery.source_records.update(getattr(self, "_history_ids", {}).get(key, ()))
                autonomous = getattr(self, "autonomous", None)
                rows = autonomous.reward_reply_snapshot() if isinstance(autonomous, Autonomous) else ()
                source_ids, people, records = set(), set(), set()
                recent = await asyncio.to_thread(for_reward, getattr(self, "history", None), rows,
                    self.cfg.get("TWITCH_CHANNEL", ""), user, user_id, time.time(), question=question,
                    profiles=self.ai_router.profiles if isinstance(self.ai_router, AIModelRouter) else (),
                    source_ids=source_ids, source_people=people, source_records=records)
                delivery.source_message_ids.update(source_ids)
                delivery.source_people.update(people)
                delivery.source_records.update(records)
                delivery.loading = False
                if delivery.disputed_records.intersection(delivery.source_records):
                    cancel.set()
                for event in delivery.pending_events:
                    delivery.moderate(event)
                delivery.pending_events.clear()
                origins = tuple(getattr(self, 'history_recipients', {}).get(key, ()))
                if cancel.is_set():
                    continue
                history_recipients = ('',) * max(0, len(history) - len(origins)) + origins[-len(history):] if history else ()
                fragments = getattr(self, "fragments", None)
                if fragments is not None:
                    fragments.check(question, user_id, "reward-input", remember=True)
                async def approve(answer):
                    nonlocal recorded_review
                    check_candidate_source(str(answer))
                    text = clean_text(f"@{user} {str(answer)}", CHAT_MAX_CHARS)
                    if fragments is not None and fragments.check(str(answer), user_id, "public-replies"):
                        raise SafetyBlocked(SafetyReview("blocked", "", ("privacy_blocked",)))
                    model = getattr(self.ai_router, "last_model", "")
                    model = model if isinstance(model, str) and model else self.cfg.get("AI_MODEL", "")
                    review = local_review(text, target=user, limit=CHAT_MAX_CHARS)
                    await self.safety_decision(record_id, review)
                    recorded_review = review
                    if review.status != "local_allowed":
                        raise SafetyBlocked(review)
                    await self.history_update(record_id, "generated", answer=str(answer), model=model)
                    # Only reward replies can publish after local checks alone.
                    # Keep the journal verdict local and bind approval to this text/policy.
                    return text, replace(review, status="allowed")
                deadline = time.monotonic() + REWARD_TOTAL_TIMEOUT_SECONDS
                answer = await ask()
                try:
                    text, approval = await approve(answer)
                    sending_answer = True
                    if isinstance(answer, LocalReply) and answer.creative_card_id is not None:
                        await self.say(writer, text, approval=approval, delivery=delivery, local_bundle=answer.local_bundle,
                                       creative_card_id=answer.creative_card_id)
                    else:
                        await self.say(writer, text, approval=approval, delivery=delivery)
                except LocalResultError:
                    sending_answer = False
                    print("Локальный контекст: отсылка устарела; готовлю обычный ответ на награду.", flush=True)
                    await self.history_update(record_id, "skipped", reason="Локальная отсылка отменена перед отправкой.")
                    delivery.write_started = False
                    record_id = await self.history_add("generating", viewer=user, viewer_id=user_id, question=question,
                                                       redemption_id=redemption_id)
                    delivery.record_id = record_id
                    answer = await ask(allow_creative=False)
                    if is_local_service_output(answer):
                        raise LocalResultError("Некорректный обычный ответ после отмены локальной отсылки.")
                    text, approval = await approve(answer)
                    sending_answer = True
                    await self.say(writer, text, approval=approval, delivery=delivery)
                sending_answer = False
                if delivery.delivery_status:
                    continue
                sent_answer = text
                if cancel.is_set():
                    continue
                answer = str(answer)
                if fragments is not None and not cancel.is_set():
                    fragments.check(answer, user_id, "public-replies", remember=True)
                await self.history_update(record_id, "sent", sent_text=text)
                if cancel.is_set() or delivery.delivery_status:
                    continue
                metadata = {"record_id": record_id} if isinstance(self.autonomous, Autonomous) else {}
                self.autonomous.remember_reply(answer, target=user, source="reward", question=question,
                                               user_id=user_id, **metadata)
                # Refresh insertion order only after a successful publication.
                pairs = self.histories.pop(key, deque(maxlen=10))
                pairs.append((question, answer))
                self.histories[key] = pairs
                times = self.history_times.pop(key, deque(maxlen=10))
                times.append(time.time())
                self.history_times[key] = times
                if not hasattr(self, 'history_recipients'):
                    self.history_recipients = {}
                recipients = self.history_recipients.setdefault(key, deque(history_recipients, maxlen=10))
                recipients.append(user)
                if hasattr(self, "_history_ids"):
                    self._history_ids.setdefault(key, deque(maxlen=10)).append(record_id)
                if len(self.histories) > MAX_HISTORY_VIEWERS:
                    oldest = next(iter(self.histories))
                    del self.histories[oldest]
                    self.history_times.pop(oldest, None)
                    self.history_recipients.pop(oldest, None)
                    if hasattr(self, "_history_ids"):
                        self._history_ids.pop(oldest, None)
                emit_ui("reply", state="sent", record_id=record_id or "")
                print(f"Ответ отправлен для {user}", flush=True)
            except asyncio.CancelledError:
                deliveries.pop(redemption_id, None)
                cancel.set()
                if delivery.delivery_status:
                    await self.history_update(record_id, delivery.delivery_status, reason="Twitch отклонил сообщение во время отправки.")
                elif sent_answer is not None:
                    await self.history_update(record_id, "sent", sent_text=sent_answer)
                elif delivery.write_started:
                    await self.history_update(record_id, "send_error", reason="Отправка прервана после передачи в сокет; проверьте доставку и возврат баллов вручную.")
                    print(f"Награда {redemption_id} от {user}: отправка прервана после записи в сокет; проверьте доставку и возврат баллов вручную.", flush=True)
                else:
                    await self.history_update(record_id, "cancelled", reason="Ответ прерван при остановке или разрыве соединения.")
                    print(f"Награда {redemption_id} от {user}: ответ прерван; проверьте возврат баллов вручную.", flush=True)
                raise
            except PrivacyViolation as exc:
                await self.safety_decision(record_id, SafetyReview("blocked", "", ("privacy_blocked",),
                    stage=getattr(exc, "stage", "answer")))
                await self.refuse(writer, user, user_id, question, PRIVACY_REFUSAL,
                                  "Запрос или ответ отклонён защитой личных данных.", record_id,
                                  redemption_id=redemption_id, record_safety=False, delivery=delivery)
            except (PrivacyAnalysisLimit, PrivacyCheckError) as exc:
                await self.safety_decision(record_id, SafetyReview('error', '', (exc.code,),
                                           stage=getattr(exc, 'stage', 'answer')))
                await self.history_update(record_id, 'error', answer='', context=None, reason=exc.code)
                print('Проверка приватности: ' + exc.code, flush=True)
            except SafetyBlocked as exc:
                if exc.review is not recorded_review:
                    await self.safety_decision(record_id, exc.review)
                reason = ",".join(exc.review.reasons)
                status = "error" if exc.review.status == "error" else "cancelled" if exc.review.status == "cancelled" else "rejected"
                await self.history_update(record_id, status, answer="", context=None, reason=reason)
                print("Проверка безопасности: " + reason, flush=True)
                await self.refuse(writer, user, user_id, question, SAFETY_REFUSAL, reason, record_id,
                    redemption_id=redemption_id, status=status, delivery=delivery)
            except Exception as exc:
                if cancel.is_set():
                    continue
                await self.history_update(record_id, "send_error" if sending_answer else "error", reason=str(exc))
                safe_error = redact_secret(str(exc), self.cfg.get("AI_API_KEY", ""))
                print(f"Ошибка ответа для {user} (награда {redemption_id}): {safe_error}; проверьте возврат баллов вручную.", flush=True)
                if sending_answer:
                    # Twitch may have received the write even if drain failed.
                    continue
                try:
                    notice = f"@{user} сейчас не получается ответить, попробуй позже."
                    await self.say(writer, notice, delivery=delivery)
                    await self.history_update(record_id, "error", sent_text=notice)
                except Exception as send_error:
                    await self.history_update(record_id, "send_error", reason=str(send_error))
            finally:
                moderated = deliveries.pop(redemption_id, None) is not None and cancel.is_set()
                cancel.set()
                scope.__exit__(None, None, None)
                self._paid_busy = False
                try:
                    if delivery.delivery_status:
                        pass  # The NOTICE handler owns the final state.
                    elif moderated and sent_answer is None and delivery.write_started:
                        await self.history_update(record_id, "send_error", reason="Модерация при отправке. Проверьте доставку.")
                    elif moderated and sent_answer is None:
                        print(f'Награда {redemption_id}: отменена модерацией; проверьте возврат баллов вручную.', flush=True)
                        await self.history_update(record_id, 'cancelled', reason='moderation_cancelled')
                    elif moderated:
                        await self.history_update(record_id, 'sent', sent_text=sent_answer, reason='moderation_cancelled')
                finally:
                    queue.task_done()
                    emit_ui("queue", size=queue.qsize(), phase="finished")

    async def connection(self) -> None:
        if getattr(self, "_stop_requested", False):
            return
        emit_ui("chat", state="connecting")
        self._chat_ready = asyncio.Event()
        if hasattr(self, "_recent_sends"):
            self._recent_sends.clear()
        access_token = await twitch_call(
            get_access_token, self.cfg["TWITCH_CLIENT_ID"], self.cfg["TWITCH_BOT_NAME"],
            ROOT / ".twitch_token.json",
        )
        if getattr(self, "_stop_requested", False):
            return
        queue: asyncio.Queue = asyncio.Queue(maxsize=MAX_QUEUED_QUESTIONS)
        async def on_question(user: str, user_id: str, question: str, redemption_id: str) -> None:
            refusal = self.refusal_for(user, user_id, question)
            if not refusal:
                self.autonomous.interrupt()
            delivery = self.deliveries[redemption_id] = RewardDelivery(user, user_id)
            try:
                intake = asyncio.create_task(self.history_add(
                    "queued", viewer=user, viewer_id=user_id, question=safe_history_text(question),
                    redemption_id=redemption_id))
                try:
                    record_id = await asyncio.shield(intake)
                except asyncio.CancelledError:
                    # The SQLite thread can still commit after EventSub is cancelled.
                    record_id = await intake
                    if record_id:
                        await self.history_update(record_id, "cancelled", reason="Соединение закрыто при приёме вопроса.")
                    else:
                        await asyncio.to_thread(self.history.defer_reward, self.cfg["TWITCH_CHANNEL"], redemption_id)
                    raise
                if record_id is None:
                    print(f"Награда {redemption_id}: запись не удалась. Ответ не отправлен, проверьте возврат.", flush=True)
                    await asyncio.to_thread(self.history.defer_reward, self.cfg["TWITCH_CHANNEL"], redemption_id)
                    self.deliveries.pop(redemption_id, None)
                    return
                delivery.record_id = record_id
                if refusal:
                    try:
                        await self.refuse(writer, user, user_id, question, *refusal,
                                          record_id=record_id, redemption_id=redemption_id, delivery=delivery)
                    finally:
                        self.deliveries.pop(redemption_id, None)
                    return
            except BaseException:
                self.deliveries.pop(redemption_id, None)
                raise
            try:
                queue.put_nowait((user, user_id, question, redemption_id))
            except asyncio.QueueFull:
                self.deliveries.pop(redemption_id, None)
                print(f"Награда {redemption_id} от {user}: очередь заполнена; проверьте возврат баллов вручную.", flush=True)
                await self.history_update(record_id, "error", reason="Очередь вопросов заполнена.")
                if delivery.cancel.is_set():
                    return
                notice = f"@{user} очередь переполнена, сообщи владельцу канала о возврате баллов."
                try:
                    await self.say(writer, notice)
                except BaseException:
                    await self.history_update(record_id, "send_error", reason="Не удалось передать уведомление Twitch.")
                    raise
                await self.history_update(record_id, "error", sent_text=notice)
                return
            emit_ui("queue", size=queue.qsize(), phase="queued")
            print(f"Вопрос от {user} принят (в очереди: {queue.qsize()})", flush=True)

        listener = RewardListener(
            self.cfg["TWITCH_CLIENT_ID"], self.cfg["TWITCH_CHANNEL"],
            ROOT / ".twitch_broadcaster_token.json", on_question,
            reward_title=self.cfg["TWITCH_REWARD_TITLE"],
        )
        listener.seen_ids = self.seen_redemptions
        listener.recent_ids = self.recent_redemptions
        await listener.prepare()
        if getattr(self, "_stop_requested", False):
            return
        reader, writer = await asyncio.wait_for(asyncio.open_connection(
            "irc.chat.twitch.tv", 6697, ssl=ssl.create_default_context()
        ), timeout=20)
        worker = asyncio.create_task(self.worker(writer, queue))
        rewards_task = None
        reader_task = None
        autonomous_task = None
        category_task = None
        stop_task = None
        try:
            await self.send(writer, "PASS oauth:" + access_token)
            await self.send(writer, "NICK " + self.cfg["TWITCH_BOT_NAME"])
            await self.send(writer, "CAP REQ :twitch.tv/tags twitch.tv/commands")
            await self.send(writer, "JOIN #" + self.cfg["TWITCH_CHANNEL"])
            rewards_task = asyncio.create_task(listener.run())
            self.autonomous.connect(
                lambda text, valid, reserve, **kwargs: self.say_autonomous(
                    writer, text, valid, reserve, pending=self.autonomous.reviewing, **kwargs),
                lambda: self._paid_busy or not queue.empty(),
            )
            autonomous_task = asyncio.create_task(self.autonomous.run())

            async def poll_category() -> None:
                # Best-effort background category sync; never blocks IRC, rewards or opens browser OAuth.
                while True:
                    try:
                        token = await listener._token(interactive=False)
                        info = await twitch_call(
                            fetch_channel_info, self.cfg["TWITCH_CLIENT_ID"], token, listener.broadcaster_id
                        )
                        self.autonomous.set_stream_category(info.get("game_name", ""))
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        pass
                    await asyncio.sleep(180)

            category_task = asyncio.create_task(poll_category())
            async def read_chat() -> None:
                awaiting_pong = False
                while True:
                    timeout = (min(IRC_PONG_TIMEOUT, IRC_IDLE_TIMEOUT) if awaiting_pong
                               else min(IRC_PING_INTERVAL, IRC_IDLE_TIMEOUT))
                    try:
                        raw = await asyncio.wait_for(reader.readline(), timeout)
                    except asyncio.TimeoutError:
                        if awaiting_pong:
                            raise
                        await self.send(writer, "PING :tmi.twitch.tv")
                        awaiting_pong = True
                        continue
                    if not raw:
                        break
                    awaiting_pong = False
                    line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
                    message = parse_irc(line)
                    if message is None or message.malformed and message.command not in ("CLEARMSG", "CLEARCHAT"):
                        continue
                    command = message.command
                    if command == "PING":
                        if payload := pong_payload(message):
                            await self.send(writer, "PONG " + payload)
                    elif command in ("366", "ROOMSTATE") and message.channel == self.cfg["TWITCH_CHANNEL"].casefold():
                        self._chat_ready.set()
                        emit_ui("chat", state="ready")
                    elif (command == "JOIN" and message.channel == self.cfg["TWITCH_CHANNEL"].casefold()
                          and message.prefix.split("!", 1)[0].casefold() == self.cfg["TWITCH_BOT_NAME"].casefold()):
                        self._chat_ready.set()
                        emit_ui("chat", state="ready")
                    elif command == "RECONNECT":
                        return
                    elif command == "NOTICE" and "Login authentication failed" in message.text:
                        raise RuntimeError("Twitch отклонил OAuth-токен")
                    elif command in ("PRIVMSG", "CLEARMSG", "CLEARCHAT"):
                        if message.channel == self.cfg["TWITCH_CHANNEL"].casefold():
                            self._chat_ready.set()
                        self.autonomous.receive(line)
                        event = moderation_event(line, self.cfg["TWITCH_CHANNEL"])
                        if event is not None:
                            for delivery in self.deliveries.values():
                                delivery.moderate(event)
                            self.fragments.clear(event.user_id or None)
                            # Reward history is also a source of AI context, even
                            # when autonomous participation is disabled.
                            if event.kind in ("all", "uncertain"):
                                self.histories.clear()
                                self.history_times.clear()
                                self.history_recipients.clear()
                                self._history_ids.clear()
                            elif event.kind == "user":
                                keys_to_clear = set()
                                if event.user_id:
                                    keys_to_clear.add(event.user_id)
                                elif event.login:
                                    keys_to_clear.add('login:' + event.login.casefold())
                                    for candidate_key, recips in list(self.history_recipients.items()):
                                        if any(r.casefold() == event.login.casefold() for r in recips):
                                            keys_to_clear.add(candidate_key)
                                for k in keys_to_clear:
                                    self.histories.pop(k, None)
                                    self.history_times.pop(k, None)
                                    self.history_recipients.pop(k, None)
                                    self._history_ids.pop(k, None)
                            await asyncio.to_thread(self.history.flush_moderation)
                    elif command == "NOTICE":
                        msg_id = message.tags.get("msg-id", "")
                        if (msg_id in NEGATIVE_NOTICE_IDS
                                and (not message.channel or message.channel == self.cfg["TWITCH_CHANNEL"].casefold())):
                            await self._reject_send(msg_id)
                            print(f"Twitch отклонил сообщение ({msg_id}): {message.text}; проверьте доставку и возврат баллов вручную.", flush=True)
                        else:
                            print("Twitch: " + message.text, flush=True)

            reader_task = asyncio.create_task(read_chat())
            self._starting = None
            watched = [worker, reader_task, rewards_task, autonomous_task]
            if self._stop_event is not None:
                stop_task = asyncio.create_task(self._stop_event.wait())
                watched.append(stop_task)
            done, _ = await asyncio.wait(watched, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                if task is not stop_task:
                    task.result()
        finally:
            self._starting = None
            self._chat_ready = None
            emit_ui("chat", state="disconnected")
            emit_ui("eventsub", state="disconnected")
            self.autonomous.disconnect()
            self.autonomous.emit_status()
            self.fragments.clear()
            self.histories.clear()
            self.history_times.clear()
            self.history_recipients.clear()
            self._history_ids.clear()
            if stop_task is not None:
                stop_task.cancel()
            if autonomous_task is not None:
                autonomous_task.cancel()
            if category_task is not None:
                category_task.cancel()
            self.history.write_timeout = .1
            worker.cancel()
            if reader_task is not None:
                reader_task.cancel()
            if rewards_task is not None:
                rewards_task.cancel()
            await asyncio.gather(*(task for task in (stop_task, worker, reader_task, rewards_task, autonomous_task, category_task) if task), return_exceptions=True)
            while not queue.empty():
                user, user_id, question, redemption_id = queue.get_nowait()
                delivery = self.deliveries.pop(redemption_id, None)
                if delivery is not None and delivery.record_id is not None:
                    await self.history_update(delivery.record_id, "cancelled", reason="Соединение закрыто до обработки вопроса.")
                else:
                    await self.history_add("cancelled", viewer=user, viewer_id=user_id, question=question,
                                           redemption_id=redemption_id, reason="Соединение закрыто до обработки вопроса.")
                print(f"Награда {redemption_id} от {user}: соединение закрыто до ответа; проверьте возврат баллов вручную.", flush=True)
                queue.task_done()
            self.deliveries.clear()
            self.history.write_timeout = 2.0
            emit_ui("queue", size=0, phase="finished")
            writer.close()
            try:
                await asyncio.wait_for(writer.wait_closed(), .5)
            except Exception:
                pass

    async def run(self) -> None:
        self._stop_loop = asyncio.get_running_loop()
        self._stop_event = asyncio.Event()
        failures = 0
        if getattr(self, "_stop_requested", False):
            self._stop_event.set()
        try:
            while not getattr(self, "_stop_requested", False):
                started = time.monotonic()
                try:
                    print(f"Подключаюсь к чату #{self.cfg['TWITCH_CHANNEL']}...", flush=True)
                    self._starting = asyncio.current_task()
                    try:
                        await self.connection()
                    except asyncio.CancelledError:
                        if getattr(self, "_stop_requested", False):
                            break
                        raise
                    finally:
                        self._starting = None
                    if getattr(self, "_stop_requested", False):
                        break
                except (OSError, asyncio.IncompleteReadError, asyncio.TimeoutError) as exc:
                    if getattr(self, "_stop_requested", False):
                        break
                    emit_ui("chat", state="error")
                    print(f"Ошибка соединения: {exc}", flush=True)
                if time.monotonic() - started >= 300:
                    failures = 0
                delay = retry_delay(failures)
                failures += 1
                print(f"Соединение закрыто. Повтор через {delay} с.", flush=True)
                sleep_task = asyncio.create_task(asyncio.sleep(delay))
                stop_task = asyncio.create_task(self._stop_event.wait())
                done, pending = await asyncio.wait((sleep_task, stop_task), return_when=asyncio.FIRST_COMPLETED)
                for task in pending:
                    task.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
                for task in done:
                    if task is sleep_task:
                        task.result()
        finally:
            self._stop_loop = None
            self._stop_event = None
            self.autonomous.close()


if __name__ == "__main__":
    from app_version import log_startup
    log_startup()
    try:
        asyncio.run(Bot(config()).run())
    except (ValueError, RuntimeError) as exc:
        print(exc, flush=True)
        raise SystemExit(1)
    except KeyboardInterrupt:
        print("Бот остановлен", flush=True)
