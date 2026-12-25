"""Low-priority, bounded chat participation with live local settings."""

from runtime_events import emit_ui

import asyncio
from collections import OrderedDict, deque
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from functools import wraps
import json
import hashlib
import math
import os
from pathlib import Path
import random
import re
import time
from threading import Event, RLock
# Shared module reference retained for existing network test hooks.
import urllib.request
import uuid

from ai_client import RequestTrace, clean_text, redact_secret
from privacy import FragmentGuard, PrivacyAnalysisLimit, PrivacyCheckError, PrivacyViolation, contains_private_data, unsafe_question
from irc import moderation_event, parse_irc
from reply_rules import CHAT_MAX_CHARS
from safety_settings import PolicyStore, policy_scope, run_with_policy, current_policy
from safety import SafetyBlocked, SafetyReview, review_candidate, validate_publication, publication_guard
from local_context import LocalBundle, LocalResultError
from autonomous_context import capture_autonomous_context
from conversation_roles import identity_context, is_bot_praise
from participation import (DEFAULT_AUTONOMOUS_PROMPT, LEGACY_AUTONOMOUS_PROMPTS, Decision, PARTICIPATION,
                           ParticipationError, RequestCancelled, check_basis, parse_decision, repeats,
                           request_decision, still_relevant)
from participation_gate import GREETING_INTERVAL_SECONDS


DEFAULTS_GENERATION = 2
LEGACY_CHECK_INTERVAL = (45, 90)
PRAISE_FOLLOWUP_WINDOW_SECONDS = 90


def state_locked(method):
    @wraps(method)
    def locked(self, *args, **kwargs):
        with self._state_lock:
            return method(self, *args, **kwargs)
    return locked


@dataclass(frozen=True)
class AutoSettings:
    enabled: bool = False
    mode: str = "preview"
    participation: str = "balanced"
    autonomous_prompt: str = DEFAULT_AUTONOMOUS_PROMPT
    context_count: int = 20
    freshness_seconds: int = 240
    active_seconds: int = 60
    check_min_seconds: int = 12
    check_max_seconds: int = 20
    pause_seconds: int = 180
    hourly_limit: int = 8
    min_messages: int = 2
    min_authors: int = 2
    max_chars: int = 220
    settle_seconds: int = 3
    max_wait_seconds: int = 12
    reply_ttl_seconds: int = 45
    request_hourly_limit: int = 60
    allow_unaddressed: bool = True
    selector_model: str = ""


MINIMUM_VALUES = {
    "context_count": 1, "freshness_seconds": 0,
    "active_seconds": 0, "check_min_seconds": 0,
    "check_max_seconds": 0, "pause_seconds": 0,
    "hourly_limit": 0, "min_messages": 1,
    "min_authors": 1, "max_chars": 1,
    "settle_seconds": 0, "max_wait_seconds": 0,
    "reply_ttl_seconds": 0, "request_hourly_limit": 0,
}


def validate_settings(raw: dict) -> AutoSettings:
    if not isinstance(raw, dict):
        raise ValueError("Настройки самостоятельных реплик должны быть объектом.")
    values = asdict(AutoSettings())
    values.update({key: value for key, value in raw.items() if key in values})
    if type(values["enabled"]) is not bool or values["mode"] not in ("preview", "publish"):
        raise ValueError("Некорректный режим самостоятельных реплик.")
    if type(values["allow_unaddressed"]) is not bool:
        raise ValueError("Настройка общих реплик без @ника должна быть переключателем.")
    selector_model = values["selector_model"]
    if (not isinstance(selector_model, str) or len(selector_model.strip()) > 200
            or any(ord(char) < 32 or 127 <= ord(char) <= 159 for char in selector_model)
            or any(char.isspace() for char in selector_model.strip())):
        raise ValueError("Модель выбора ситуации: нужен корректный ID модели до 200 символов без пробелов.")
    selector_model = selector_model.strip()
    if selector_model and contains_private_data(selector_model):
        raise ValueError("В ID модели выбора ситуации не должно быть защищённых данных.")
    values["selector_model"] = selector_model
    if not isinstance(values["participation"], str) or values["participation"] not in PARTICIPATION:
        raise ValueError("Некорректный характер участия в разговоре.")
    prompt = values["autonomous_prompt"]
    if (not isinstance(prompt, str) or len(prompt) > 10000
            or any((ord(char) < 32 and char not in "\n\r\t") or 127 <= ord(char) <= 159 for char in prompt)):
        raise ValueError("Инструкции самостоятельного режима: нужен текст до 10000 символов без управляющих знаков.")
    for key, minimum in MINIMUM_VALUES.items():
        if type(values[key]) is not int or values[key] < minimum or values[key] > 2_147_483_647:
            raise ValueError(f"{key}: нужно целое число от {minimum} до 2147483647.")
    if values["check_min_seconds"] > values["check_max_seconds"]:
        raise ValueError("Минимальный интервал проверки не может быть больше максимального.")
    if values["settle_seconds"] > values["max_wait_seconds"]:
        raise ValueError("Ожидание паузы не может быть больше максимального ожидания фрагмента.")
    if values["active_seconds"] > values["freshness_seconds"]:
        raise ValueError("Окно активности не может быть больше срока хранения контекста.")
    if max(values["min_messages"], values["min_authors"]) > values["context_count"]:
        raise ValueError("Минимум сообщений и авторов не может превышать размер контекста.")
    return AutoSettings(**values)


def load_settings(path: Path) -> tuple[AutoSettings, str]:
    if not path.exists():
        return AutoSettings(), "missing"
    raw = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(raw, dict) or raw.get("version") != 1:
        raise ValueError("autonomous.json: неизвестный формат настроек.")
    settings = validate_settings(raw.get("settings"))
    if settings.autonomous_prompt in LEGACY_AUTONOMOUS_PROMPTS:
        settings = replace(settings, autonomous_prompt=DEFAULT_AUTONOMOUS_PROMPT)
    raw_generation = raw.get("defaults_generation", 0)
    if type(raw_generation) is not int or raw_generation < DEFAULTS_GENERATION:
        updates = {}
        if ((settings.check_min_seconds, settings.check_max_seconds) == LEGACY_CHECK_INTERVAL
                and settings.reply_ttl_seconds <= 45):
            updates["check_min_seconds"] = AutoSettings.check_min_seconds
            updates["check_max_seconds"] = AutoSettings.check_max_seconds
        if settings.pause_seconds == 300:
            updates["pause_seconds"] = AutoSettings.pause_seconds
        if settings.request_hourly_limit == 40:
            updates["request_hourly_limit"] = AutoSettings.request_hourly_limit
        if settings.reply_ttl_seconds == 30:
            updates["reply_ttl_seconds"] = AutoSettings.reply_ttl_seconds
        if settings.min_messages == 3:
            updates["min_messages"] = AutoSettings.min_messages
        if updates:
            settings = replace(settings, **updates)
    # Include the actual values so hand-edited files invalidate pending decisions too.
    return settings, str(raw.get("revision", "")) + json.dumps(asdict(settings), sort_keys=True)


def write_json(path: Path, data: dict):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        with temporary.open("x", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass


def save_settings(path: Path, settings: AutoSettings):
    settings = validate_settings(asdict(settings))
    write_json(path, {"version": 1, "defaults_generation": DEFAULTS_GENERATION,
                      "revision": uuid.uuid4().hex, "settings": asdict(settings)})


class ChatBuffer:
    def __init__(self):
        self.messages = deque()
        self.sequence = 0
        self.seen = deque(maxlen=1000)
        self._fingerprints: dict[int, bytes] = {}
        self._co_authors: dict[int, set[tuple[str, str, str]]] = {}
        self.deleted = OrderedDict()
        self.cutoffs = OrderedDict()
        self.fragments = FragmentGuard()

    def clear(self):
        self.messages.clear()
        self.seen.clear()
        self._fingerprints.clear()
        self._co_authors.clear()
        self.fragments.clear()

    def unique_authors(self, rows) -> set[str]:
        authors = {row["author"] for row in rows}
        for row in rows:
            for co_author, _uid, _mid in self._co_authors.get(row["sequence"], ()):
                authors.add(co_author)
        return authors

    def reset_session(self):
        self.clear()
        self.deleted.clear()
        self.cutoffs.clear()

    def moderate(self, event, now):
        removed = [row for row in self.messages if event.affects(row)]
        if event.kind in ("all", "uncertain"):
            self.seen.clear()
        else:
            removed_ids = {row.get("message_id") for row in removed}
            self.seen = deque((row for row in self.seen if row[2] not in removed_ids), maxlen=1000)
        self.messages = deque(row for row in self.messages if not event.affects(row))
        for row in removed:
            self._fingerprints.pop(row["sequence"], None)
            self._co_authors.pop(row["sequence"], None)
        if event.kind in ("all", "uncertain"):
            self._fingerprints.clear()
            self._co_authors.clear()
        elif event.kind in ("user", "message"):
            for seq, co in list(self._co_authors.items()):
                filtered = {ca for ca in co if not event.affects(
                    {"author": ca[0], "user_id": ca[1], "message_id": ca[2]})}
                if filtered:
                    self._co_authors[seq] = filtered
                else:
                    self._co_authors.pop(seq, None)
        ids = {row["message_id"] for row in removed if row.get("message_id")}
        if event.message_id:
            ids.add(event.message_id)
        for identity in ids:
            self.deleted[identity] = now
            self.deleted.move_to_end(identity)
        while len(self.deleted) > 1000:
            self.deleted.popitem(last=False)
        if event.timestamp and event.kind in ("user", "all"):
            key = ("id", event.user_id) if event.user_id else ("login", event.login) if event.login else ("all", "")
            self.cutoffs[key] = (now, max(event.timestamp, self.cutoffs.get(key, (now, 0))[1]))
            self.cutoffs.move_to_end(key)
            while len(self.cutoffs) > 256:
                self.cutoffs.popitem(last=False)
        if event.user_id:
            self.fragments.clear(event.user_id)
        else:
            self.fragments.clear()
        return removed

    def fresh(self, now, settings, *, prune=True):
        messages = self.messages if prune else self.messages.copy()
        while messages and now - messages[0]["time"] > settings.freshness_seconds:
            dropped = messages.popleft()
            if prune:
                self._fingerprints.pop(dropped["sequence"], None)
                self._co_authors.pop(dropped["sequence"], None)
        while len(messages) > settings.context_count:
            dropped = messages.popleft()
            if prune:
                self._fingerprints.pop(dropped["sequence"], None)
                self._co_authors.pop(dropped["sequence"], None)
        return list(messages)

    def add_irc(self, line, channel, bot_name, now, settings):
        self.deleted = OrderedDict((key, at) for key, at in self.deleted.items() if now - at <= 300)
        self.cutoffs = OrderedDict((key, row) for key, row in self.cutoffs.items() if now - row[0] <= 300)
        message = parse_irc(line)
        if (message is None or message.malformed or message.command != "PRIVMSG"
                or message.channel != channel.casefold() or len(message.params) != 1):
            return False
        tags, text = message.tags, message.text
        author = message.prefix.split("!", 1)[0].casefold()
        if not re.fullmatch(r"[a-z0-9_]{1,25}", author) or author == bot_name.casefold() or tags.get("custom-reward-id"):
            return False
        try:
            if unsafe_question(text):
                return False
        except PrivacyAnalysisLimit:
            return False
        uid = tags.get("user-id", "")
        mid = tags.get("id", "")
        if mid and mid in self.deleted:
            return False
        sent = tags.get("tmi-sent-ts", "")
        if re.fullmatch(r"[0-9]{1,16}", sent):
            for key in (("all", ""), ("id", uid), ("login", author)):
                if key in self.cutoffs and int(sent) <= self.cutoffs[key][1]:
                    return False
        conversation = tags.get("reply-thread-parent-msg-id") or tags.get("reply-parent-msg-id") or "sender"
        if self.fragments.check(text, uid, conversation, remember=True):
            return False
        text = " ".join(text.split())
        if (not text or len(text) > 500 or text.startswith(("!", "/", "."))
                or any(ord(c) < 32 for c in text) or not any(c.isalnum() for c in text)
                or re.search(r"(.)\1{7,}", text, re.IGNORECASE)
                or len(re.findall(r"https?://", text)) >= 2):
            return False
        normalized = " ".join(re.findall(r"\w+", text.casefold()))
        words = normalized.split()
        if len(words) >= 8 and len(set(words)) <= 2:
            return False
        self.fresh(now, settings)
        while self.seen and now - self.seen[0][0] > settings.freshness_seconds:
            self.seen.popleft()
        fingerprint = hashlib.sha256(normalized.encode("utf-8")).digest()
        if tags.get("id") and any(row[2] == tags["id"] for row in self.seen):
            return False
        if any(row[1] == fingerprint for row in self.seen):
            # Keep copy-pasta from flooding the prompt, but still count distinct
            # authors who asked the same thing toward min_authors.
            if sum(row[3] == author and now - row[0] < 10 for row in self.seen) < 3:
                for existing in reversed(self.messages):
                    seq = existing["sequence"]
                    if self._fingerprints.get(seq) == fingerprint:
                        if existing["author"] != author:
                            co = self._co_authors.setdefault(seq, set())
                            if len(co) < 1000:
                                co.add((author, uid if re.fullmatch(r"[0-9]{1,30}", uid) else "", mid))
                        break
                self.seen.append((now, fingerprint, tags.get("id", ""), author))
            return False
        if sum(row[3] == author and now - row[0] < 10 for row in self.seen) >= 3:
            return False
        self.seen.append((now, fingerprint, tags.get("id", ""), author))
        self.sequence += 1
        self._fingerprints[self.sequence] = fingerprint
        self.messages.append({"author": author, "text": text, "time": now,
                              "sequence": self.sequence,
                              "user_id": tags.get("user-id", "") if re.fullmatch(r"[0-9]{1,30}", tags.get("user-id", "")) else "",
                              "message_id": tags.get("id", "")[:100],
                              "reply_parent_id": tags.get("reply-parent-msg-id", "")[:100],
                              "reply_parent_user_id": tags.get("reply-parent-user-id", "") if re.fullmatch(r"[0-9]{1,30}", tags.get("reply-parent-user-id", "")) else "",
                              "reply_parent_login": tags.get("reply-parent-user-login", "").casefold() if re.fullmatch(r"[A-Za-z0-9_]{1,25}", tags.get("reply-parent-user-login", "")) else "",
                              "thread_id": tags.get("reply-thread-parent-msg-id", "")[:100],
                              "mentions": tuple(dict.fromkeys(re.findall(r"(?<!\w)@([a-z0-9_]{1,25})(?!\w)", text.casefold())))})
        self.fresh(now, settings)
        return True


STREAM_CATEGORY_TTL_SECONDS = 600


@dataclass(frozen=True)
class Pending:
    future: object
    generation: int
    messages: tuple
    new_ids: frozenset
    started_at: float
    cancel: object = None
    window: object = None
    local_snapshot: object = None
    history_ref: object = None
    policy: object = None
    review_ref: object = None
    answer_model: str = ''
    request_trace: object = field(default_factory=RequestTrace)
    mode: str = ''
    base_delay: float | None = None
    reply_sources: tuple = ()
    stream_category: str = ''
    praise_followup: bool = False
    praise_ids: frozenset = frozenset()


def _reply_sources(replies, channel):
    """Keep moderation identities independent of deque eviction and worker data."""
    for reply in replies:
        yield dict(channel=channel, author=reply.get("target", ""), user_id=reply.get("user_id", ""))
        for source in reply.get("source_rows", ()):
            yield dict(channel=channel, message_id=source.get("message_id", ""),
                       user_id=source.get("user_id", ""), author=source.get("author", ""))


def _selector_floor(ttl):
    # Leave short user-defined windows alone. At normal TTLs reserve time for
    # generation and review before spending the very first HTTP attempt.
    return min(7, ttl // 3 + 1) if ttl >= 15 else 0


def _generator_floor(ttl):
    # Keep time for both writing and publication review at normal TTLs.
    return min(7, ttl // 4) if ttl >= 15 else 0


def _review_floor(ttl):
    # Avoid spending a doomed HTTP review when only 1–2 seconds remain at normal TTLs.
    return min(3, ttl // 10) if ttl >= 15 else 0


def _review_reserve(ttl):
    # On normal 25s+ TTLs, prevent a slow generator call from eating the last
    # seconds needed for publication review.
    return 5.0 if ttl >= 25 else 0.0


def _age_ms(seconds):
    return max(0, int(seconds * 1000))


@dataclass
class RequestWindow:
    deadline: float
    monotonic_deadline: float

    def remaining(self, now, monotonic_now):
        return min(self.deadline - now, self.monotonic_deadline - monotonic_now)

    def tighten(self, deadline):
        # Preserve the wall/monotonic offset captured at submission, even when
        # the system clock changes while the selector is running.
        difference = min(0, deadline - self.deadline)
        self.deadline += difference
        self.monotonic_deadline += difference


_quota_lock = RLock()


@contextmanager
def _quota_file_lock(root):
    """Serialize read/reserve/rollback across controllers and processes."""
    root.mkdir(exist_ok=True, parents=True)
    with _quota_lock, (root / ".autonomous-quota.lock").open("a+b") as stream:
        locked = False
        deadline = time.monotonic() + 0.5
        while True:
            try:
                if os.name == "nt":
                    import msvcrt
                    stream.seek(0)
                    msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.01)
        try:
            yield
        finally:
            if locked and os.name == "nt":
                try:
                    import msvcrt
                    stream.seek(0)
                    msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass


class Autonomous:
    def __init__(self, cfg, root, *, profiles=None, memory_data=None,
                 clock=time.time, monotonic_clock=time.monotonic,
                 choose_delay=random.uniform, request=request_decision, emit=None, local_manager=None,
                 history_store=None, fragment_guard=None):
        self.cfg, self.root = cfg, root
        self.safety_store = PolicyStore(root)
        self.clock, self.choose_delay, self.request = clock, choose_delay, request
        self.monotonic_clock = monotonic_clock
        self.profiles, self.memory_data = profiles or [], memory_data
        self.emit = emit or self._print_event
        self.local_manager = local_manager
        self.history_store = history_store
        self.output_fragments = fragment_guard or FragmentGuard()
        self.local_revision = local_manager.snapshot().revision if local_manager is not None else None
        self.settings = AutoSettings()
        # HTTP reservations and publication share one atomic quota file.
        self._state_lock = RLock()
        self.revision = ""
        self.buffer = ChatBuffer()
        self.generation = 0
        self.connected = False
        self.last_checked = 0
        self.next_check = 0
        self._error_cooldown_until = 0.0
        self.schema_errors = 0
        self.previous_ttl_timeout = False
        self.quota_skips = 0
        self.quota_checked = 0
        self.consecutive_silents = 0
        self.batch_started = None
        self.last_message_at = 0
        self.pending = None
        self.preparing = None
        self.reviewing = None
        self.moderation_generation = -1
        self.executor = None
        self.sender = None
        self.paid_busy = lambda: False
        self.quota = []
        self.requests = []
        self.greeting_checks = {}
        self.last_text = ""
        self.recent_replies = deque(maxlen=10)
        self.recent_candidates = deque(maxlen=20)
        self.consumed_ids = deque(maxlen=1000)
        self.quota_error = False
        self._safety_stat = None
        self._safety_invalid = False
        self._last_ui_status = ""
        self._last_ui_reason = ""
        self._stream_category = ""
        self._stream_category_at = float("-inf")
        self._quota_revision = None
        self._other_channels = {}
        self._load_quota()
        self.refresh()

    def set_stream_category(self, game_name: str):
        """Store Twitch channel category with a bounded TTL; ignore unsafe/empty text."""
        value = clean_text(str(game_name or ""), 100)
        if value and contains_private_data(value):
            value = ""
        with self._state_lock:
            self._stream_category = value
            self._stream_category_at = self.monotonic_clock() if value else float("-inf")

    def current_stream_category(self) -> str:
        with self._state_lock:
            if not self._stream_category:
                return ""
            if self.monotonic_clock() - self._stream_category_at > STREAM_CATEGORY_TTL_SECONDS:
                self._stream_category = ""
                self._stream_category_at = float("-inf")
                return ""
            return self._stream_category

    def emit_status(self, last_status=None, last_reason=None):
        """Emit safe scalar quota/status telemetry outside critical send paths."""
        with self._state_lock:
            now = self.clock()
            if last_status is not None:
                self._last_ui_status = str(last_status)
                raw_reason = "" if last_reason is None else str(last_reason).split(",", 1)[0].strip()
                self._last_ui_reason = raw_reason if re.fullmatch(r"[a-z0-9_]{1,48}", raw_reason) else ""
            quota, requests = self._hourly_usage(now)
            payload = dict(
                enabled=bool(self.settings.enabled),
                mode=self.settings.mode,
                requests_used=len(requests),
                requests_limit=int(self.settings.request_hourly_limit),
                replies_used=len(quota),
                replies_limit=int(self.settings.hourly_limit),
                last_status=self._last_ui_status,
                last_reason=self._last_ui_reason,
                wait_reason=self._check_reason(now, quota, requests, scheduled=True),
            )
        emit_ui("autonomous", **payload)

    def refresh_safety(self):
        try:
            stat = self.safety_store.path.stat()
            marker = (stat.st_mtime_ns, stat.st_size)
        except OSError:
            marker = None
        if marker != self._safety_stat:
            self._safety_stat = marker
            self._safety_invalid = bool(self.safety_store.snapshot().error)

    def _print_event(self, event):
        print("AUTO_EVENT " + json.dumps(event, ensure_ascii=False), flush=True)

    def event(self, status, text="", action="", reason="", *, target="", basis=()):
        self.emit({"time": datetime.fromtimestamp(self.clock(), timezone.utc).isoformat(),
                   "status": status, "action": action, "text": redact_secret(text, self.cfg.get("AI_API_KEY", "")),
                   "reason": reason, "target": target, "basis": list(basis)})

    @contextmanager
    def _quota_transaction(self):
        try:
            with self._state_lock, _quota_file_lock(self.root):
                self._load_quota()
                if self.quota_error:
                    raise RequestCancelled(code="quota_storage_error")
                yield
        except OSError:
            self.quota_error = True
            raise RequestCancelled(code="quota_storage_error") from None

    def _load_quota(self):
        path = self.root / "autonomous-quota.json"
        if not path.exists():
            return
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            channel = self.cfg.get("TWITCH_CHANNEL", "").casefold()
            revision = (channel, raw.get("revision"))
            if revision == self._quota_revision and revision[1]:
                return
            # Legacy single-channel counters belong to the first channel using
            # the file. Keep top-level counters for older readers.
            current = raw.get("channel", channel)
            self._other_channels = dict(raw.get("other_channels", {}))
            self._other_channels[current] = {k: raw.get(k) for k in ("times", "requests", "last_text") if k in raw}
            own = self._other_channels.pop(channel, {"times": []})
            times = own["times"]
            requests = own.get("requests", [])
            if any(not isinstance(rows, list) or any(type(t) not in (int, float) or not math.isfinite(t) for t in rows)
                   for rows in (times, requests)):
                raise ValueError("invalid quota")
            greeting_checks = raw.get('greeting_checks', {})
            if (not isinstance(greeting_checks, dict)
                    or any(not isinstance(channel, str) or not re.fullmatch(r'[a-z0-9_]{1,25}', channel)
                           or type(at) not in (int, float) or not math.isfinite(at)
                           for channel, at in greeting_checks.items())):
                raise ValueError('invalid greeting quota')
            self.quota = sorted(t for t in times if self.clock() - t < 3600)
            self.requests = sorted(t for t in requests if self.clock() - t < 3600)
            self.greeting_checks = {channel: at for channel, at in greeting_checks.items()
                                    if self.clock() - at < GREETING_INTERVAL_SECONDS}
            self.last_text = (clean_text(redact_secret(str(own.get("last_text", "")), self.cfg.get("AI_API_KEY", "")), 450)
                              if self.quota else "")
            self._quota_revision = revision
        except (OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError):
            self.quota_error = True
            self.event("error", reason="Не удалось прочитать счётчик самостоятельных реплик. Проверьте autonomous-quota.json.")

    @state_locked
    def refresh(self):
        try:
            settings, revision = load_settings(self.root / "autonomous.json")
        except (OSError, ValueError, TypeError):
            settings, revision = AutoSettings(), "invalid"
        if revision == self.revision:
            return
        self.settings, self.revision = settings, revision
        emit_ui("settings", section="autonomous", version=revision)
        self.interrupt()
        self.buffer.clear()
        if not settings.enabled:
            self.recent_replies.clear()
            self.recent_candidates.clear()
        self.next_check = self.clock()
        self._error_cooldown_until = 0.0
        self.consecutive_silents = 0
        self.schema_errors = 0
        self.quota_skips = self.quota_checked = 0
        self.event("settings", reason=("Настройки повреждены: режим выключен." if revision == "invalid" else
                   "Режим выключен." if not settings.enabled else
                   "Предпросмотр включён." if settings.mode == "preview" else "Публикация включена."))
        # refresh() also runs inside the final publication guard. Leave UI
        # delivery to the worker's startup snapshot or the next tick.
        self._last_ui_status = "settings"
        self._last_ui_reason = "settings_invalid" if revision == "invalid" else ""

    def schedule(self, base=None, started_at=None):
        if base is None:
            base = self.choose_delay(self.settings.check_min_seconds, self.settings.check_max_seconds)
        step = {'active': .05, 'balanced': .10, 'cautious': .15}[self.settings.participation]
        factor = 1 + step * min(4, self.consecutive_silents)
        delay = max(base, min(base * factor, .7 * self.settings.reply_ttl_seconds))
        self.next_check = (self.clock() if started_at is None else started_at) + delay

    def interrupt(self):
        with self._state_lock:
            self.generation += 1
            self.previous_ttl_timeout = False
            for pending in (self.preparing, self.pending, self.reviewing):
                if pending is not None and pending.cancel is not None:
                    pending.cancel.set()
            # A reward or settings change closes the old opportunity, even if
            # a later chat batch still contains its original messages.
            self.consume(row["sequence"] for row in self.buffer.messages)
            self.last_checked = self.buffer.sequence
            self.batch_started = None

    @state_locked
    def connect(self, sender, paid_busy):
        self.sender, self.paid_busy = sender, paid_busy
        self.connected = True
        self.interrupt()
        self.buffer.reset_session()
        self.schema_errors = self.quota_skips = self.quota_checked = 0
        self.consecutive_silents = 0
        self.next_check = self.clock()
        self._error_cooldown_until = 0.0

    @state_locked
    def disconnect(self):
        self.connected = False
        self.interrupt()
        self.buffer.reset_session()
        self.recent_replies.clear()
        self.recent_candidates.clear()
        self.output_fragments.clear()
        self.reviewing = None

    def receive(self, line):
        with self._state_lock:
            event = moderation_event(line, self.cfg["TWITCH_CHANNEL"])
            if event is not None and self.connected:
                if self.history_store is not None:
                    self.history_store.note_moderation(self.cfg["TWITCH_CHANNEL"], event)
                removed = self.buffer.moderate(event, self.clock())
                self.output_fragments.clear(event.user_id or None)
                active = self.preparing or self.pending or self.reviewing
                affected = active is not None and (
                    any(event.affects(row) for row in active.messages)
                    or any(row["channel"] == self.cfg["TWITCH_CHANNEL"].casefold() and event.affects(row)
                           for row in active.reply_sources))
                if affected or event.kind in ("all", "uncertain"):
                    if active is not None and active.cancel is not None:
                        active.cancel.set()
                    self.moderation_generation = active.generation if active is not None else self.generation
                    self.generation += 1
                    self.previous_ttl_timeout = False
                removed_sequences = {row["sequence"] for row in removed}
                self.recent_replies = deque((row for row in self.recent_replies
                    if not removed_sequences.intersection(row.get("basis", ()))
                    and not any(event.affects(source) for source in row.get("source_rows", ()))
                    and not (event.user_id and row.get("user_id") == event.user_id)
                    and not (event.login and row["target"] == event.login)), maxlen=10)
                if event.kind in ("all", "uncertain") or affected:
                    self.recent_replies.clear()
                # Candidate history and the old publication fingerprint can
                # otherwise bring a removed discussion back into a later prompt.
                if removed or affected or event.kind in ("all", "uncertain"):
                    self.recent_candidates.clear()
                    self.last_text = ""
                if event.kind == "all":
                    self.recent_replies.clear()
                    self.batch_started = None
                    self.last_checked = self.buffer.sequence
                self.event("skipped", reason="moderation_cancelled")
                return
            if self.connected and self.settings.enabled:
                now = self.clock()
                if self.buffer.add_irc(line, self.cfg["TWITCH_CHANNEL"], self.cfg["TWITCH_BOT_NAME"], now, self.settings):
                    if now - self.last_message_at > self.settings.active_seconds:
                        self.consecutive_silents = 0
                    if self.batch_started is None or now - self.last_message_at > self.settings.max_wait_seconds:
                        self.batch_started = now
                    self.last_message_at = now

    @state_locked
    def remember_reply(self, text, *, target="", source="autonomous", question="", basis=(), user_id="", source_rows=(),
                       record_id=None, praise_followup=False):
        if not self.connected or not self.settings.enabled:
            return
        self.recent_replies.append({"record_id": record_id, "time": self.clock(), "text": clean_text(
            redact_secret(text, self.cfg.get("AI_API_KEY", "")), 450), "target": target, "source": source,
            "question": clean_text(redact_secret(question, self.cfg.get("AI_API_KEY", "")), 400), "basis": tuple(basis),
            "user_id": user_id, "status": "sent", "channel": self.cfg.get("TWITCH_CHANNEL", ""),
            "praise_followup": bool(praise_followup),
            "basis_messages": tuple({"author": row["author"], "text": row["text"]} for row in source_rows
                                    if row["sequence"] in basis),
            "source_rows": tuple({key: row.get(key, "") for key in ("message_id", "user_id", "author")} for row in source_rows)})

    @state_locked
    def forget_reply(self, record_id):
        if any(row.get("record_id") == record_id for row in self.recent_replies):
            self.recent_replies = deque((row for row in self.recent_replies if row.get("record_id") != record_id),
                                        maxlen=10)
            # A pending selection may already have copied this text.
            if self._checking():
                self.interrupt()

    @state_locked
    def reward_reply_snapshot(self):
        rows = deepcopy(self.recent_replies)
        for row in rows:
            if row['source'] == 'reward' and row['target']:
                row['text'] = clean_text(f"@{row['target']} {row['text']}", CHAT_MAX_CHARS)
        return tuple(rows)

    def _hourly_usage(self, now):
        return ([t for t in self.quota if now - t < 3600],
                [t for t in self.requests if now - t < 3600])

    def _checking(self):
        return self.preparing is not None or self.pending is not None or self.reviewing is not None

    def _settling(self, now):
        return (self.batch_started is not None and now - self.last_message_at < self.settings.settle_seconds
                and now - self.batch_started < self.settings.max_wait_seconds)

    def _quota_short_for_cycle(self, now, requests):
        """On normal hourly budgets, avoid starting a 3-call cycle with <3 slots left."""
        limit = self.settings.request_hourly_limit
        if len(requests) >= limit:
            return True
        if limit < 6:
            return False
        ttl = self.settings.reply_ttl_seconds
        still_active = sum(1 for t in requests if now + ttl - t < 3600)
        return limit - still_active < 3

    def _praise_followup_ids(self, now, rows) -> frozenset[int]:
        """Allow at most one warm follow-up within 120s of a bot reply when viewers praise/thank the bot."""
        if not rows or not self.recent_replies:
            return frozenset()
        channel = self.cfg.get("TWITCH_CHANNEL", "").casefold()
        last = next((r for r in reversed(self.recent_replies)
                     if r.get("channel", channel).casefold() == channel), None)
        if last is None or last.get("praise_followup"):
            return frozenset()
        if now - last["time"] > PRAISE_FOLLOWUP_WINDOW_SECONDS or now < last["time"] - 1.0:
            return frozenset()
        ttl = self.settings.reply_ttl_seconds
        fresh_unread = [row for row in rows
                        if row["sequence"] > self.last_checked
                        and now - row["time"] <= ttl
                        and row["time"] >= last["time"] - 1.0]
        if not fresh_unread:
            return frozenset()
        identities = identity_context(self.cfg, rows, self.profiles, self.memory_data)
        return frozenset(row["sequence"] for row in fresh_unread
                         if is_bot_praise(row, identities, recent_bot_reply=True))

    def _check_reason(self, now, quota, requests, *, new_context=True, scheduled=False):
        """Only the scheduler waits for a new batch, an idle worker and the next check."""
        settings = self.settings
        if self.revision == "invalid":
            return "settings_invalid"
        if not settings.enabled:
            return "disabled"
        if self.quota_error:
            return "quota_storage_error"
        if not self.connected:
            return "disconnected"
        if self.paid_busy():
            return "paid_priority"
        if scheduled and self._safety_invalid:
            return "settings_invalid"
        if scheduled and self._checking():
            return "checking"
        if new_context and self._quota_short_for_cycle(now, requests):
            return "quota_exhausted"
        if len(quota) >= settings.hourly_limit:
            return "publication_quota_exhausted"
        rows = self.buffer.fresh(now, settings, prune=False) if scheduled else self.buffer.messages
        active_praise = (not new_context and self._checking()
                         and getattr(self.preparing or self.pending or self.reviewing, "praise_followup", False))
        praise_followup = active_praise or (new_context and bool(self._praise_followup_ids(now, rows)))
        if quota and now - quota[-1] < settings.pause_seconds and not praise_followup:
            return "pause"
        if scheduled and now < self.next_check:
            if not (praise_followup and now >= self._error_cooldown_until):
                return "waiting_next_check"
        if (not rows or now - rows[-1]["time"] > settings.active_seconds
                or new_context and rows[-1]["sequence"] <= self.last_checked
                or scheduled and self.batch_started is None):
            return "no_messages"
        if not praise_followup:
            if len(rows) < settings.min_messages:
                return "min_messages"
            if len(self.buffer.unique_authors(rows)) < settings.min_authors:
                return "min_authors"
        if scheduled and self._settling(now):
            return "settling"
        return "ready"

    @state_locked
    def wait_reason(self):
        """Read the scheduler state without consuming chat, quota or a decision."""
        now = self.clock()
        return self._check_reason(now, *self._hourly_usage(now), scheduled=True)

    @state_locked
    def eligible(self, *, new_context=True):
        now = self.clock()
        self.quota, self.requests = self._hourly_usage(now)
        if not self.quota:
            self.last_text = ""
        self.buffer.fresh(now, self.settings)
        return self._check_reason(now, self.quota, self.requests, new_context=new_context) == "ready"

    def write_quota(self, quota, requests, text):
        channel = self.cfg.get("TWITCH_CHANNEL", "").casefold()
        revision = uuid.uuid4().hex
        write_json(self.root / "autonomous-quota.json", {
            "channel": channel, "revision": revision, "other_channels": self._other_channels,
            "times": quota, "requests": requests, "last_text": text, "greeting_checks": self.greeting_checks})
        self._quota_revision = (channel, revision)

    def greeting_ready(self, channel=None):
        with self._state_lock:
            channel = (self.cfg.get('TWITCH_CHANNEL', '') if channel is None else channel).casefold()
            return self.clock() - self.greeting_checks.get(channel, float('-inf')) >= GREETING_INTERVAL_SECONDS

    def consume(self, ids):
        for value in ids:
            if value not in self.consumed_ids:
                self.consumed_ids.append(value)

    def reserve(self, text, basis=(), *, before_commit=None):
        with self._quota_transaction():
            now = self.clock()
            quota = [t for t in self.quota if now - t < 3600] + [now]
            if len(quota) > self.settings.hourly_limit:
                raise RequestCancelled(code="publication_quota_exhausted")
            self.write_quota(quota, self.requests, text)
            # Storage can outlive the opportunity or a settings revision. Keep
            # the in-memory reservation uncommitted until the last check; no
            # Twitch write or preview has happened, so rollback is still safe.
            if before_commit is not None:
                try:
                    before_commit()
                except RequestCancelled:
                    try:
                        self.write_quota(self.quota, self.requests, self.last_text)
                    except OSError:
                        self.quota_error = True
                        raise RequestCancelled(code='quota_storage_error') from None
                    raise
            self.quota, self.last_text = quota, text
            self.recent_candidates.append((now, text))
            self.consume(basis)

    def before_request(self, generation, cancel, window, local_snapshot=None, request_trace=None, channel=None,
                       *, selected_plan=None, messages=(), new_ids=()):
        """Reserve each attempted HTTP call durably, from the AI worker."""
        with self._quota_transaction():
            if not self.safety_store.is_current(current_policy()):
                raise SafetyBlocked(SafetyReview("cancelled", "", ("policy_changed",)))
            remaining = window.remaining(self.clock(), self.monotonic_clock())
            try:
                _, revision = load_settings(self.root / "autonomous.json")
            except (OSError, ValueError, TypeError):
                revision = "invalid"
            if cancel.is_set() or generation != self.generation:
                raise RequestCancelled(code='moderation_cancelled' if generation == self.moderation_generation else 'cancelled')
            if revision != self.revision or (local_snapshot is not None and not self.local_manager.is_current(local_snapshot)):
                raise RequestCancelled(code='settings_changed')
            if self.paid_busy():
                raise RequestCancelled(code='paid_priority')
            if remaining <= 0:
                raise RequestCancelled(code='ttl_expired')
            if not self.eligible(new_context=False):
                raise RequestCancelled()
            if len(self.requests) >= self.settings.request_hourly_limit:
                raise RequestCancelled(code='quota_exhausted')
            selecting = request_trace is not None and request_trace.stage == 'selector_request'
            generating = selected_plan is not None or (request_trace is not None and request_trace.stage == 'generator_request')
            reviewing = request_trace is not None and request_trace.stage == 'review_request'
            ttl = self.settings.reply_ttl_seconds
            floor = (_selector_floor(ttl) if selecting else
                     _generator_floor(ttl) if generating else
                     _review_floor(ttl) if reviewing else 0)
            considers_greeting = selecting and request_trace.considers_greeting
            channel = (self.cfg.get('TWITCH_CHANNEL', '') if channel is None else channel).casefold()
            if considers_greeting and not self.greeting_ready(channel):
                if not request_trace.has_non_greeting_opportunity:
                    raise RequestCancelled()
                # Keep a real new question eligible if the greeting snapshot
                # changed. A selected greeting will be rejected before generation.
                request_trace.considers_greeting = False
                considers_greeting = False
            remaining = window.remaining(self.clock(), self.monotonic_clock())
            if selecting:
                request_trace.metadata['basis_age_ms'] = _age_ms(self.settings.reply_ttl_seconds - remaining)
            if remaining <= 0 or remaining < floor:
                raise RequestCancelled(code='ttl_expired')
            if selected_plan is not None:
                # Prompt preparation can outlive the selected opportunity. Keep
                # this final freshness check and HTTP reservation under one lock.
                self.before_generation(selected_plan, messages, new_ids, generation, cancel, window, request_trace)
            requests = self.requests + [self.clock()]
            previous_greeting_checks = self.greeting_checks
            if considers_greeting:
                self.greeting_checks = {name: at for name, at in previous_greeting_checks.items()
                                        if self.clock() - at < GREETING_INTERVAL_SECONDS}
                self.greeting_checks[channel] = self.clock()
            try:
                self.write_quota(self.quota, requests, self.last_text)
            except OSError:
                self.greeting_checks = previous_greeting_checks
                self.quota_error = True
                raise RequestCancelled(code='quota_storage_error') from None
            self.requests = requests
            remaining = window.remaining(self.clock(), self.monotonic_clock())
            # Storage itself can take longer than the remaining TTL. This is
            # the sole rollback: under the same lock, before any HTTP starts.
            # A network failure never enters this branch or refunds an attempt.
            code = ('ttl_expired' if remaining <= 0 else
                    'cancelled' if cancel.is_set() or generation != self.generation else
                    'paid_priority' if self.paid_busy() else '')
            if not code:
                try:
                    _, latest_revision = load_settings(self.root / 'autonomous.json')
                except (OSError, ValueError, TypeError):
                    latest_revision = 'invalid'
                if latest_revision != self.revision or (local_snapshot is not None and not self.local_manager.is_current(local_snapshot)):
                    code = 'settings_changed'
                elif not self.safety_store.is_current(current_policy()):
                    code = 'policy_changed'
            remaining = window.remaining(self.clock(), self.monotonic_clock())
            if selecting:
                request_trace.metadata['basis_age_ms'] = _age_ms(self.settings.reply_ttl_seconds - remaining)
            if not code and (remaining <= 0 or remaining < floor):
                code = 'ttl_expired'
            if code:
                previous = requests[:-1]
                self.greeting_checks = previous_greeting_checks
                try:
                    self.write_quota(self.quota, previous, self.last_text)
                except OSError:
                    self.quota_error = True
                    raise RequestCancelled(code='quota_storage_error') from None
                self.requests = previous
                raise RequestCancelled(code=code)
            # The transport applies its own timeout cap. Reserve time for review
            # when generation starts with plenty of TTL on normal windows.
            reserve = _review_reserve(ttl) if generating else 0.0
            if reserve and remaining > 15.0:
                return max(15.0, remaining - reserve)
            return remaining

    def before_generation(self, plan, messages, new_ids, generation, cancel, window, request_trace=None):
        with self._state_lock:
            window.tighten(max(row["time"] for row in messages if row["sequence"] in plan.basis)
                           + self.settings.reply_ttl_seconds)
            decision = Decision("reply", target=plan.target, basis=plan.basis, reason=plan.reason)
            remaining = window.remaining(self.clock(), self.monotonic_clock())
            if request_trace is not None:
                request_trace.metadata["ttl_left_ms"] = _age_ms(remaining)
            if remaining <= 0 or remaining < _generator_floor(self.settings.reply_ttl_seconds):
                raise RequestCancelled(code='ttl_expired')
            if cancel.is_set() or generation != self.generation or set(plan.basis).intersection(self.consumed_ids):
                raise RequestCancelled(code='cancelled')
            if not still_relevant(decision, messages, self.buffer.fresh(self.clock(), self.settings),
                                  new_ids, self.clock(), self.settings,
                                  observer_greeting=bool(request_trace and request_trace.observer_greeting)):
                raise RequestCancelled(code='stale_context')

    async def finish_history(self, pending, status, *, decision=None, reason="", sent_text=""):
        if decision and decision.basis:
            times = [row["time"] for row in pending.messages if row["sequence"] in decision.basis]
            if times:
                pending.request_trace.metadata["basis_age_ms"] = _age_ms(self.clock() - max(times))
        if self.history_store is None:
            return
        ref = pending.history_ref
        record_id = ref[0] if ref else None
        mode = pending.mode or self.settings.mode
        if record_id is None:
            # Injectable request implementations may omit the observer. Keep
            # only their explicit anchors, never attach the entire chat batch.
            context = None
            if (status not in ("rejected", "skipped", "cancelled", "error") and reason != "moderation_cancelled"
                    and decision is not None and decision.action != "silent"):
                context = {"conversation": [dict(row) for row in pending.messages
                            if row["sequence"] in decision.basis], "basis": list(decision.basis)}
            record_id = await asyncio.to_thread(self.history_store.add, "autonomous",
                "silent" if decision is not None and decision.action == "silent" else "generated" if decision else status,
                channel=self.cfg.get("TWITCH_CHANNEL", ""), model=pending.answer_model or self.cfg.get("AI_MODEL", ""),
                mode=mode, viewer=decision.target if decision else "",
                action=decision.action if decision else "", answer=decision.reply if context is not None else "",
                reason=decision.reason if decision else reason, context=context)
            if ref is not None:
                ref[0] = record_id
        if record_id:
            # A silent model result has no context or outgoing message, even
            # when its request was cancelled before the controller consumed it.
            detail_status = "silent" if decision is not None and decision.action == "silent" else status
            fields = {"sent_text": sent_text}
            if status in ("rejected", "skipped", "cancelled", "error"):
                fields["answer"] = ""
                fields["context"] = None
            elif decision is not None and decision.action != "silent":
                fields["answer"] = decision.reply
                recipient = next((row for row in pending.messages if row["sequence"] in decision.basis
                                  and decision.target and row["author"] == decision.target), {})
                fields["viewer_id"] = recipient.get("user_id", "")
                if ref is not None and len(ref) > 1:
                    fields["context"] = ref[1]
            if reason:
                fields["reason"] = reason
            await asyncio.to_thread(self.history_store.update, record_id, detail_status, **fields)
            review = pending.review_ref[0] if pending.review_ref else None
            if review is not None and (
                    (status in ("skipped", "cancelled") and review.allowed)
                    or (reason in ("moderation_cancelled", "policy_changed") and reason not in review.reasons)):
                review = replace(review, status="cancelled", text="",
                                 reasons=(reason or "cancelled",), stage="publication")
            if review is None:
                review = SafetyReview('local_allowed' if status in {'silent', 'sent', 'preview'} else
                                      'error' if status in {'error', 'send_error'} else 'cancelled', '',
                                      (reason,) if reason else (), stage=pending.request_trace.stage)
            if review is not None:
                trace = pending.request_trace
                review = replace(review, http_attempts=trace.counts(), twitch_attempted=trace.twitch_attempted,
                                 reasons=review.reasons + tuple(trace.diagnostics),
                                 context_metadata=review.context_metadata + tuple(trace.metadata.items()))
                await asyncio.to_thread(self.history_store.safety_event,
                    "preview" if mode == "preview" else "autonomous", review, record_id=record_id)

    async def record_selector_skip(self, reason, expired=0, *, basis_age_ms=None):
        if self.history_store is None:
            return
        metadata = dict(ttl_skips=expired, quota_skips=self.quota_skips, backoff=self.consecutive_silents, candidates=0)
        if basis_age_ms is not None:
            metadata['basis_age_ms'] = basis_age_ms
        review = SafetyReview('cancelled', '', (reason,), stage='selector_request',
                              http_attempts=(0, 0, 0), twitch_attempted=False,
                              context_metadata=tuple(metadata.items()))
        self.quota_skips = 0
        await asyncio.to_thread(self.history_store.safety_event,
                                'preview' if self.settings.mode == 'preview' else 'autonomous', review)

    async def tick(self):
        if self.history_store is not None:
            await asyncio.to_thread(self.history_store.flush_moderation)
        self.refresh()
        self.refresh_local()
        self.refresh_safety()
        if self.pending is not None and self.pending.future.done():
            pending = self.pending
            self.pending = None
            self.reviewing = pending
            with policy_scope(self.safety_store, pending.policy):
                def current():
                    self.refresh()
                    return (self.safety_store.is_current(current_policy()) and pending.generation == self.generation
                            and (pending.cancel is None or not pending.cancel.is_set()) and self.eligible(new_context=False)
                            and (pending.local_snapshot is None or self.local_manager.is_current(pending.local_snapshot))
                            and (pending.window is None or pending.window.remaining(self.clock(), self.monotonic_clock()) > 0)
                            and self.clock() - pending.started_at <= self.settings.reply_ttl_seconds)
                def cancellation_reason(fallback):
                    if not self.safety_store.is_current(current_policy()):
                        return 'policy_changed'
                    if pending.generation == self.moderation_generation:
                        return 'moderation_cancelled'
                    if self.paid_busy():
                        return 'paid_priority'
                    if (pending.window is not None and pending.window.remaining(self.clock(), self.monotonic_clock()) <= 0
                            or self.clock() - pending.started_at > self.settings.reply_ttl_seconds):
                        return 'ttl_expired'
                    if pending.local_snapshot is not None and not self.local_manager.is_current(pending.local_snapshot):
                        return 'settings_changed'
                    if pending.generation != self.generation or pending.cancel is not None and pending.cancel.is_set():
                        return 'cancelled'
                    return fallback
                # Consume completion even if publication has become ineligible.
                # Its failure code is evidence; a successful stale result still cannot publish.
                completion_error = None
                cooldown = False
                try:
                    result = pending.future.result()
                except Exception as exc:
                    completion_error = exc
                schema_error = isinstance(completion_error, ParticipationError) and (
                    completion_error.code.startswith('autonomous_selection_schema') or
                    completion_error.code in {'autonomous_selection_json', 'autonomous_selection_roles'})
                if pending.generation == self.generation:
                    if schema_error:
                        self.schema_errors += 1
                    elif pending.request_trace.attempts['selector'] or pending.request_trace.selector_silent:
                        self.schema_errors = 0
                if completion_error is None and not current():
                    cancel_code = cancellation_reason('cancelled')
                    await self.finish_history(pending, "skipped", reason=cancel_code)
                    self.event("error" if self.quota_error else "skipped", reason=(
                        "Не удалось сохранить счётчик AI-запросов. Самостоятельные запросы остановлены."
                        if self.quota_error else
                        "Подготовленная реплика отменена: изменились настройки, контекст или очередь наград либо истёк срок ответа."))
                    self.emit_status("error" if self.quota_error else "skipped",
                                     "quota_storage_error" if self.quota_error else cancel_code)
                else:
                    try:
                        stage = "autonomous_validation"
                        if completion_error is not None:
                            raise completion_error
                        # Injected request implementations are checked by the same protocol.
                        decision = parse_decision(json.dumps({key: getattr(result, key)
                            for key in ("action", "text", "target", "basis", "reason")}), self.settings.max_chars)
                        local_bundle = getattr(result, "local_bundle", None)
                        creative_card_id = getattr(result, "creative_card_id", None)
                        if creative_card_id is not None and (self.local_manager is None
                                or not isinstance(local_bundle, LocalBundle)
                                or creative_card_id not in local_bundle.candidate_ids):
                            raise LocalResultError("Некорректная локальная отсылка.")
                        check_basis(decision, pending.messages, pending.new_ids)
                        if redact_secret(decision.reply, self.cfg.get("AI_API_KEY", "")) != decision.reply:
                            raise ValueError("secret in reply")
                        invalid_reason = 'cancelled'
                        def valid(*, lease_reserved=False):
                            nonlocal invalid_reason
                            invalid_reason = 'cancelled'
                            if (not current() or set(decision.basis).intersection(self.consumed_ids)
                                    or (isinstance(local_bundle, LocalBundle)
                                        and not self.local_manager.is_current(local_bundle.snapshot))
                                    or (creative_card_id is not None and not lease_reserved
                                        and not self.local_manager.is_allowed(local_bundle, creative_card_id))):
                                return False
                            if not still_relevant(decision, pending.messages,
                                    self.buffer.fresh(self.clock(), self.settings), pending.new_ids, self.clock(), self.settings,
                                    observer_greeting=pending.request_trace.observer_greeting):
                                invalid_reason = 'stale_context'
                                return False
                            return True
                        def validate_reservation(*, lease_reserved=False):
                            if not valid(lease_reserved=lease_reserved):
                                raise RequestCancelled(code=cancellation_reason(invalid_reason))
                        text = decision.reply
                        approval = None
                        if decision.action != "silent" and valid():
                            addressed = next((row for row in pending.messages if row["sequence"] in decision.basis
                                              and (not decision.target or row["author"] == decision.target)), {})
                            target_id = addressed.get("user_id", "")
                            if self.output_fragments.check(decision.text, target_id, "public-replies"):
                                raise SafetyBlocked(SafetyReview("blocked", "", ("privacy_blocked",)))
                            try:
                                # Journal prompts, viewer notes and recent replies are not review inputs.
                                generated = pending.history_ref[1] if pending.history_ref else None
                                evidence = {key: generated[key] for key in (
                                    "conversation", "participation_plan", "confirmed_recipients", "participation_mode")
                                    if isinstance(generated, dict) and key in generated}
                                scene = capture_autonomous_context(
                                    self.cfg, decision, pending.messages, evidence,
                                    local_bundle=local_bundle, stream_category=pending.stream_category,
                                )
                            except (PrivacyViolation, PrivacyAnalysisLimit, PrivacyCheckError):
                                raise
                            except (ValueError, TypeError, KeyError, OverflowError):
                                raise ParticipationError('autonomous_review_context') from None
                            approval = await asyncio.to_thread(review_candidate, self.cfg, pending.answer_model or self.cfg.get("AI_MODEL", ""), text,
                                kind="autonomous", target=decision.target, context=scene, limit=min(self.settings.max_chars, 450),
                                before_request=lambda: self.before_request(pending.generation, pending.cancel, pending.window, pending.local_snapshot, pending.request_trace),
                                cancelled=lambda: not current(), request_trace=pending.request_trace,
                                cancellation_reason=lambda: cancellation_reason('cancelled'))
                            if pending.review_ref is not None:
                                pending.review_ref[0] = approval
                            if not self.safety_store.is_current(current_policy()):
                                approval = replace(approval, status='cancelled', text='', reasons=('policy_changed',))
                                if pending.review_ref is not None:
                                    pending.review_ref[0] = approval
                            if not approval.allowed:
                                raise SafetyBlocked(approval)
                            validate_publication(text, approval, limit=min(self.settings.max_chars, 450), target=decision.target)
                        previous = [row[1] for row in self.recent_candidates if self.clock() - row[0] < 3600]
                        previous += [row["text"] for row in self.recent_replies if self.clock() - row["time"] < 3600]
                        if self.last_text:
                            previous.append(self.last_text)
                        if decision.action == "silent":
                            if pending.request_trace.selector_silent:
                                self.consecutive_silents = min(4, self.consecutive_silents + 1)
                            await self.finish_history(pending, "silent", decision=decision)
                            self.event("silent", action=decision.action, reason=decision.reason)
                            self.emit_status("silent", decision.reason)
                        elif not valid() or (decision.action == "reply" and not decision.target and not self.settings.allow_unaddressed):
                            reason = cancellation_reason(invalid_reason)
                            await self.finish_history(pending, "skipped", decision=decision, reason=reason)
                            self.event("skipped", reason=reason)
                            self.emit_status("skipped", reason)
                        elif repeats(text, previous):
                            await self.finish_history(pending, "skipped", decision=decision, reason="Повтор недавней реплики или вопроса.")
                            self.event("skipped", reason="Повтор недавней реплики или вопроса.")
                            self.emit_status("skipped", "repeated_reply")
                        elif self.settings.mode == "preview":
                            # No await between the final reservation and display.
                            # SQLite records the outcome once, after this boundary.
                            with self._state_lock, publication_guard(text, approval,
                                    limit=min(self.settings.max_chars, 450), target=decision.target):
                                self.reserve(text, decision.basis, before_commit=validate_reservation)
                                self.consecutive_silents = 0
                                self.event("preview", text, decision.reason,
                                           reason=("Творческая карточка в предпросмотре: " + redact_secret(
                                               creative_card_id, self.cfg.get("AI_API_KEY", ""))) if creative_card_id else "",
                                           target=decision.target, basis=decision.basis)
                            await self.finish_history(pending, "preview", decision=decision)
                            self.emit_status("preview", decision.reason)
                        else:
                            kwargs = {"local_bundle": local_bundle, "creative_card_id": creative_card_id} if creative_card_id is not None else {}
                            kwargs["approval"] = approval
                            stage = "autonomous_send"
                            def reserve_send():
                                # The sender already holds the local-card lease;
                                # it must not reject its own reservation as busy.
                                self.reserve(text, decision.basis, before_commit=lambda: validate_reservation(lease_reserved=True))
                                pending.request_trace.twitch_attempted = True
                            try:
                                sent = await self.sender(text, valid, reserve_send, **kwargs)
                            except asyncio.CancelledError:
                                attempted = pending.request_trace.twitch_attempted
                                status = pending.request_trace.delivery_status or ("send_error" if attempted else "cancelled")
                                await self.finish_history(pending, status, reason="autonomous_send" if attempted else "cancelled")
                                raise
                            disputed = pending.request_trace.delivery_status
                            if (sent and not disputed and pending.generation == self.generation and self.connected
                                    and (pending.cancel is None or not pending.cancel.is_set())):
                                self.output_fragments.check(decision.text, target_id, "public-replies", remember=True)
                                self.remember_reply(text, target=decision.target, basis=decision.basis,
                                                    user_id=target_id, source_rows=pending.messages,
                                                    record_id=pending.history_ref[0] if pending.history_ref else None,
                                                    praise_followup=pending.praise_followup or bool(set(decision.basis) & pending.praise_ids))
                                self.consecutive_silents = 0
                            final_reason = ('moderation_cancelled' if pending.generation == self.moderation_generation else
                                            '' if sent else cancellation_reason(invalid_reason))
                            await self.finish_history(pending, disputed or ("sent" if sent else "skipped"), decision=decision,
                                sent_text=text if sent else "", reason=final_reason)
                            if pending.request_trace.delivery_status:
                                sent, final_reason = False, "autonomous_send"
                            self.event("published" if sent else "skipped", text if sent else "", decision.reason,
                                       final_reason,
                                       target=decision.target if sent else "", basis=decision.basis if sent else ())
                            self.emit_status("published" if sent else "skipped",
                                             decision.reason if sent else (final_reason if re.fullmatch(r"[a-z0-9_]{1,48}", final_reason) else "cancelled"))
                    except (SafetyBlocked, PrivacyViolation, PrivacyAnalysisLimit, PrivacyCheckError) as exc:
                        review = (exc.review if isinstance(exc, SafetyBlocked) else
                            SafetyReview('blocked' if isinstance(exc, PrivacyViolation) else 'error', '',
                                ('privacy_blocked' if isinstance(exc, PrivacyViolation) else exc.code,),
                                stage=getattr(exc, 'stage', pending.request_trace.stage)))
                        if pending.review_ref is not None:
                            pending.review_ref[0] = review
                        reason = ','.join(review.reasons)
                        await self.finish_history(pending, 'error' if review.status == 'error' else 'cancelled' if review.status == 'cancelled' else 'rejected', reason=reason)
                        self.event("skipped", reason=reason)
                        self.emit_status("error" if review.status == "error" else "skipped", reason)
                    except RequestCancelled as exc:
                        if exc.code == 'ttl_expired' and pending.request_trace.stage == 'selector_request':
                            metadata = pending.request_trace.metadata
                            metadata['ttl_skips'] = metadata.get('ttl_skips', 0) + metadata.get('candidates', 0)
                        status = 'error' if exc.code == 'quota_storage_error' else 'cancelled'
                        if pending.review_ref is not None:
                            previous_review = pending.review_ref[0]
                            pending.review_ref[0] = (
                                replace(previous_review, status=status, text='', reasons=(exc.code,), stage='publication')
                                if previous_review is not None else
                                SafetyReview(status, '', (exc.code,), stage=pending.request_trace.stage))
                        await self.finish_history(pending, status, reason=exc.code)
                        self.event('error' if status == 'error' else 'skipped', reason=(
                            'Не удалось сохранить счётчик AI-запросов. Самостоятельные запросы остановлены.'
                            if status == 'error' else exc.code))
                        self.emit_status('error' if status == 'error' else 'skipped', exc.code)
                    except Exception as exc:
                        code = exc.code if isinstance(exc, ParticipationError) else "autonomous_timeout" if isinstance(exc, TimeoutError) else stage
                        if pending.review_ref is not None:
                            pending.review_ref[0] = SafetyReview('error', '', (code,), stage=pending.request_trace.stage)
                        await self.finish_history(pending, "send_error" if code == "autonomous_send" else "error", reason=code)
                        # Raw rejected provider payloads and credentials are never retained.
                        self.event("error", reason=code)
                        self.emit_status("error", code)
                        cooldown = not schema_error or self.schema_errors >= 3
            with self._state_lock:
                if pending.generation == self.generation:
                    diagnostics = pending.request_trace.diagnostics
                    ttl_limited_timeout = (
                        "timeout_ttl_budget" in diagnostics
                        or (bool(pending.request_trace.metadata.get("ttl_limited"))
                            and "timeout_upstream" in diagnostics)
                    )
                    if ttl_limited_timeout:
                        cooldown = self.previous_ttl_timeout
                    elif "timeout_upstream" in diagnostics or "timeout_http" in diagnostics:
                        cooldown = True
                    self.previous_ttl_timeout = ttl_limited_timeout and not cooldown
                    if cooldown:
                        self.next_check = self.clock() + max(120, self.settings.check_max_seconds)
                        self._error_cooldown_until = self.next_check
                        self.schema_errors = 0
                    else:
                        self.schedule(pending.base_delay, pending.started_at)
            self.reviewing = None
        now = self.clock()
        if self._checking():
            self.emit_status()
            return
        if now < self.next_check:
            praise_fast = (self.connected and self.settings.enabled and self.batch_started is not None
                           and now >= self._error_cooldown_until
                           and bool(self._praise_followup_ids(now, self.buffer.fresh(now, self.settings, prune=False))))
            if not praise_fast:
                self.emit_status()
                return
        if not self.settings.enabled or self.batch_started is None:
            self.emit_status()
            return
        if not self.eligible():
            quota_short = self._quota_short_for_cycle(now, self.requests)
            if quota_short or len(self.quota) >= self.settings.hourly_limit:
                first_skip = not self.quota_checked
                self.quota_skips += max(0, self.buffer.sequence - max(self.last_checked, self.quota_checked))
                self.quota_checked = self.buffer.sequence
                if first_skip and self.quota_skips:
                    reason = ('quota_exhausted' if quota_short
                              else 'publication_quota_exhausted')
                    await self.record_selector_skip(reason)
                    self.emit_status("skipped", reason)
                    return
            self.emit_status()
            return
        if self._settling(now):
            self.emit_status()
            return
        policy = self.safety_store.snapshot()
        self._safety_invalid = bool(policy.error)
        if policy.error:
            if not getattr(self, '_safety_error_reported', False):
                self._safety_error_reported = True
                self.event('error', reason='settings_invalid')
                self.emit_status('error', 'settings_invalid')
                if self.history_store is not None:
                    await asyncio.to_thread(self.history_store.safety_event, 'autonomous',
                        SafetyReview('error', '', ('settings_invalid',), policy_version=policy.version))
            return
        self._safety_error_reported = False
        rows = tuple(dict(row) for row in self.buffer.fresh(now, self.settings))
        ttl = self.settings.reply_ttl_seconds
        praise_ids = self._praise_followup_ids(now, rows)
        in_pause = bool(self.quota and now - self.quota[-1] < self.settings.pause_seconds)
        short_chat = (len(rows) < self.settings.min_messages
                      or len(self.buffer.unique_authors(rows)) < self.settings.min_authors)
        praise_only = bool(praise_ids) and (in_pause or short_chat)
        new_rows = [row for row in rows if row["sequence"] > self.last_checked]
        new_ids = praise_ids if praise_only else frozenset(row["sequence"] for row in new_rows if now - row["time"] <= ttl)
        expired = 0 if praise_only else len(new_rows) - len(new_ids)
        self.last_checked = rows[-1]["sequence"]
        self.batch_started = None
        self.quota_checked = 0
        if not new_rows:
            return
        age_rows = [row for row in new_rows if row["sequence"] in new_ids] if praise_only else new_rows
        age = max(0, now - max(row["time"] for row in age_rows))
        if ttl <= age or ttl - age < _selector_floor(ttl):
            await self.record_selector_skip('ttl_expired', len(new_rows), basis_age_ms=_age_ms(age))
            self.emit_status("skipped", "ttl_expired")
            return
        base_delay = self.choose_delay(self.settings.check_min_seconds, self.settings.check_max_seconds)
        if self.executor is None:
            self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="autonomous-ai")
        # Recognition and HTTP both run in the same background worker, never in IRC's event loop.
        generation, cancel = self.generation, Event()
        request_trace = RequestTrace(cancel=cancel)
        request_trace.metadata.update(new_messages=len(new_ids), candidates=0, backoff=self.consecutive_silents,
                                      ttl_skips=expired, quota_skips=self.quota_skips, basis_age_ms=_age_ms(age))
        self.quota_skips = 0
        selected_plan = None
        request_channel = self.cfg.get('TWITCH_CHANNEL', '').casefold()
        deadline = now + ttl - age
        window = RequestWindow(deadline, self.monotonic_clock() + max(0, deadline - now))
        local_snapshot = self.local_manager.snapshot() if self.local_manager is not None else None
        def prepare_selection(freshest):
            # A newer filtered acknowledgement cannot extend a real candidate's TTL.
            window.tighten(freshest + ttl)
            request_trace.metadata['basis_age_ms'] = _age_ms(self.clock() - freshest)

        def prepare_generation(plan):
            nonlocal selected_plan
            self.before_generation(plan, rows, new_ids, generation, cancel, window, request_trace)
            selected_plan = plan

        recent_replies = tuple(dict(row) for row in self.recent_replies
                               if now - row["time"] < 3600 and row.get("channel", request_channel).casefold() == request_channel)
        stream_category = self.current_stream_category()
        kwargs = {"profiles": deepcopy(self.profiles), "memory_data": deepcopy(self.memory_data), "new_ids": new_ids,
                  "request_trace": request_trace,
                  "consumed_ids": tuple(self.consumed_ids),
                  "recent_replies": recent_replies,
                  "greeting_ready": self.greeting_ready(request_channel),
                  "before_request": lambda: self.before_request(generation, cancel, window, local_snapshot,
                                                                 request_trace, request_channel,
                                                                 selected_plan=selected_plan, messages=rows, new_ids=new_ids),
                  "before_selection": prepare_selection, "before_generation": prepare_generation}
        if stream_category:
            kwargs["stream_category"] = stream_category
        if praise_only or (bool(praise_ids) and new_ids <= praise_ids):
            kwargs["praise_followup"] = True
        if self.local_manager is not None:
            kwargs.update(local_manager=self.local_manager, local_snapshot=local_snapshot)
        history_ref = [None, None]
        pending = Pending(None, generation, rows, new_ids, now, cancel, window, local_snapshot,
                          history_ref, policy, [None], self.cfg.get('AI_MODEL', ''), request_trace, self.settings.mode,
                          base_delay, reply_sources=tuple(_reply_sources(recent_replies, request_channel)),
                          stream_category=stream_category, praise_followup=praise_only, praise_ids=praise_ids)
        self.preparing = pending
        try:
            # Report checking before submission, never from a reservation callback.
            self.emit_status()
            if self.history_store is not None:
                mode = self.settings.mode
                request_cfg = dict(self.cfg)
                history_ref[0] = await asyncio.to_thread(self.history_store.add, "autonomous", "generating",
                    channel=request_cfg.get("TWITCH_CHANNEL", ""), model=request_cfg.get("AI_MODEL", ""), mode=mode)
        finally:
            self.preparing = None
        if self.history_store is not None:
            if generation != self.generation or not self.connected:
                await self.finish_history(pending, "cancelled",
                    reason='moderation_cancelled' if generation == self.moderation_generation else 'cancelled')
                return
        def generated(decision, context):
            # The review snapshot is independent of SQLite journaling. It stays
            # tied to this generation/cancellation object, including headless use.
            history_ref[1] = context if not cancel.is_set() else None
            if self.history_store is not None:
                status = "silent" if decision.action == "silent" else "cancelled" if cancel.is_set() else "generated"
                fields = dict(channel=request_cfg.get("TWITCH_CHANNEL", ""), model=request_cfg.get("AI_MODEL", ""),
                    mode=mode, viewer=decision.target, action=decision.action,
                    answer="", reason="moderation_cancelled" if cancel.is_set() else decision.reason)
                # Do not persist an unreviewed candidate or a late deleted scene.
                context = None
                if history_ref[0]:
                    self.history_store.update(history_ref[0], status, context=context, **fields)
                else:
                    history_ref[0] = self.history_store.add("autonomous", status, context=context, **fields)
        kwargs["on_result"] = generated
        from functools import partial
        request = partial(run_with_policy, self.safety_store, policy, self.request)
        future = self.executor.submit(request, dict(self.cfg), rows, self.settings, **kwargs)
        self.pending = replace(pending, future=future)
        self.event("pending", reason="Выбираю один разговор; при уместном поводе подготовлю реплику.")

    @state_locked
    def refresh_local(self):
        if self.local_manager is not None:
            snapshot = self.local_manager.snapshot()
            if snapshot.revision != self.local_revision:
                self.local_revision = snapshot.revision
                self.interrupt()

    async def run(self):
        while True:
            await self.tick()
            await asyncio.sleep(0.25)

    def close(self):
        self.disconnect()
        if self.executor is not None:
            self.executor.shutdown(wait=False, cancel_futures=True)
