"""Optional structured UI telemetry. No Qt, chat text, or credential payloads."""
from dataclasses import dataclass, field
import json
import hashlib
import re
import sys
from threading import Lock
import time
import uuid
from urllib.parse import urlsplit

PREFIX = "UI_EVENT "
ALLOWED = {
    "lifecycle": {"state", "channel", "model", "reward"},
    "chat": {"state"}, "eventsub": {"state"},
    "auth": {"state", "account", "role", "url", "code", "expires_in", "reason"},
    "queue": {"size", "phase"},
    "ai": {"state", "model"},
    "reply": {"state", "record_id"},
    "settings": {"section", "version"},
    "autonomous": {"enabled", "mode", "requests_used", "requests_limit",
                   "replies_used", "replies_limit", "last_status", "last_reason", "wait_reason"},
}
INT_FIELDS = {"size", "expires_in", "requests_used", "requests_limit", "replies_used", "replies_limit"}
BOOL_FIELDS = {"enabled"}
AUTONOMOUS_MODES = {"preview", "publish"}
AUTONOMOUS_STATUSES = {"", "idle", "settings", "pending", "silent", "preview", "published", "skipped", "error"}
AUTONOMOUS_WAIT_REASONS = {
    "disabled", "settings_invalid", "quota_storage_error", "disconnected", "paid_priority",
    "quota_exhausted", "publication_quota_exhausted", "pause", "waiting_next_check",
    "no_messages", "min_messages", "min_authors", "settling", "checking", "ready",
}
CODE_RE = re.compile(r"^[a-z0-9_]{1,48}$")
_emitter = None


def revision_id(value):
    """Revisions may include prompt text internally; only an opaque digest leaves the worker."""
    return hashlib.sha256(str(value).encode("utf-8")).hexdigest()


def activation_url(value):
    try:
        parsed = urlsplit(value)
        return value if (parsed.scheme == "https" and parsed.hostname in ("twitch.tv", "www.twitch.tv")
                         and parsed.path == "/activate" and parsed.username is None and parsed.password is None
                         and parsed.port in (None, 443)) else ""
    except (ValueError, TypeError, AttributeError):
        return ""


class UiEventEmitter:
    def __init__(self, session=None, write=None, clock=time.time, secrets=()):
        self.session = session or uuid.uuid4().hex
        self.write = write or (lambda line: print(line, flush=True))
        self.clock = clock
        self.sequence = 0
        self.lock = Lock()
        self.secrets = tuple(value for value in secrets if value)
        self.settings = {}
        self._last_autonomous = None

    def emit(self, kind, **payload):
        if kind not in ALLOWED:
            return
        clean = {key: value for key, value in payload.items() if key in ALLOWED[kind]
                 and type(value) in (str, int, float, bool)}
        if kind == "settings" and "version" in clean:
            clean["version"] = revision_id(clean["version"])
        if kind == "autonomous":
            if "mode" in clean and clean["mode"] not in AUTONOMOUS_MODES:
                clean["mode"] = "preview"
            if "last_status" in clean and clean["last_status"] not in AUTONOMOUS_STATUSES:
                clean["last_status"] = ""
            if "last_reason" in clean:
                raw_reason = str(clean["last_reason"]).split(",", 1)[0].strip()
                clean["last_reason"] = raw_reason if CODE_RE.fullmatch(raw_reason) else ""
            for key in ("requests_used", "requests_limit", "replies_used", "replies_limit"):
                if key in clean:
                    if type(clean[key]) is not int or clean[key] < 0:
                        clean.pop(key, None)
            if "enabled" in clean and type(clean["enabled"]) is not bool:
                clean.pop("enabled", None)
        for key, value in tuple(clean.items()):
            if key == "wait_reason":
                if value not in AUTONOMOUS_WAIT_REASONS or any(secret in value for secret in self.secrets):
                    clean.pop(key)
            elif isinstance(value, str):
                for secret in self.secrets:
                    value = value.replace(secret, "[секрет скрыт]")
                value = " ".join(value.split())
                clean[key] = value[:300]
        if "url" in clean and not activation_url(clean["url"]):
            clean.pop("url")
        with self.lock:
            if kind == "settings":
                section, revision = clean.get("section"), clean.get("version")
                if self.settings.get(section) == revision:
                    return
                self.settings[section] = revision
            elif kind == "autonomous":
                if self._last_autonomous == clean:
                    return
                self._last_autonomous = dict(clean)
            self.sequence += 1
            envelope = {"version": 1, "session": self.session, "seq": self.sequence,
                        "time": self.clock(), "type": kind, "data": clean}
            try:
                write = self.write
                if kind == 'auth' and 'code' in clean:
                    write = getattr(sys.stdout, 'write_private_line', write)
                write(PREFIX + json.dumps(envelope, ensure_ascii=False))
            except Exception:
                # Display telemetry must never affect publication or queue processing.
                pass


def install_ui_events(emitter):
    global _emitter
    _emitter = emitter


def emit_ui(kind, **payload):
    if _emitter is not None:
        _emitter.emit(kind, **payload)
        return True
    return False


@dataclass
class RuntimeState:
    session: str = ""
    sequence: int = 0
    process: str = "idle"
    chat: str = "unknown"
    eventsub: str = "unknown"
    ai: str = "unknown"
    ai_model: str = ""
    ai_time: float = 0
    queue: int = 0
    processing: bool = False
    questions: int = 0
    answers: int = 0
    active: dict = field(default_factory=dict)
    auth: dict = field(default_factory=dict)
    settings: dict = field(default_factory=dict)
    auto_known: bool = False
    auto_enabled: bool = False
    auto_mode: str = "preview"
    auto_requests_used: int = 0
    auto_requests_limit: int = 0
    auto_replies_used: int = 0
    auto_replies_limit: int = 0
    auto_last_status: str = ""
    auto_last_reason: str = ""
    auto_wait_reason: str = ""

    def consume(self, line):
        if not line.startswith(PREFIX):
            return False
        try:
            event = json.loads(line[len(PREFIX):])
            if not isinstance(event, dict) or type(event.get("version")) is not int or event.get("version") != 1:
                return False
            kind, data = event.get("type"), event.get("data")
            session, seq = event.get("session"), event.get("seq")
            if kind not in ALLOWED or not isinstance(data, dict) or not isinstance(session, str):
                return False
            if not session or len(session) > 128:
                return False
            if any(type(value) not in (str, int, float, bool) for key, value in data.items() if key in ALLOWED[kind]):
                return False
            for key in ALLOWED[kind]:
                if key not in data:
                    continue
                value = data[key]
                if key in BOOL_FIELDS:
                    if type(value) is not bool:
                        return False
                elif key in INT_FIELDS:
                    if type(value) is not int or value < 0:
                        return False
                elif not isinstance(value, str):
                    return False
            if type(seq) is not int or seq <= 0:
                return False
            if self.session and session != self.session:
                return False
            if seq <= self.sequence:
                return False
            if not self.session:
                if kind != "lifecycle" or data.get("state") != "starting":
                    return False
                self.session = session
            if kind == "queue" and (type(data.get("size")) is not int or data["size"] < 0):
                return False
            if kind == "autonomous" and "wait_reason" in data and data["wait_reason"] not in AUTONOMOUS_WAIT_REASONS:
                return False
            self.sequence = seq
            if kind == "lifecycle":
                self.process = data.get("state", self.process)
                self.active.update({key: data[key] for key in ("channel", "model", "reward") if isinstance(data.get(key), str)})
            elif kind in ("chat", "eventsub"):
                state = data.get("state")
                if state in ("connecting", "ready", "disconnected", "error"):
                    setattr(self, kind, state)
            elif kind == "auth":
                self.auth = {key: data[key] for key in ALLOWED[kind] if key in data}
                self.auth["url"] = activation_url(self.auth.get("url", ""))
            elif kind == "queue":
                self.queue = data["size"]
                phase = data.get("phase")
                if phase == "queued":
                    self.questions += 1
                elif phase == "started":
                    self.processing = True
                elif phase == "finished":
                    self.processing = False
            elif kind == "reply" and data.get("state") == "sent":
                self.answers += 1
            elif kind == "reply" and data.get("state") == "revoked":
                self.answers = max(0, self.answers - 1)
            elif kind == "ai":
                self.ai = data.get("state", "unknown")
                self.ai_model = data.get("model", "")
                stamp = event.get("time")
                self.ai_time = stamp if type(stamp) in (int, float) else 0
            elif kind == "settings" and isinstance(data.get("section"), str):
                self.settings[data["section"]] = str(data.get("version", ""))
            elif kind == "autonomous":
                self.auto_known = True
                self.auto_wait_reason = data.get("wait_reason", self.auto_wait_reason)
                if "enabled" in data:
                    self.auto_enabled = data["enabled"]
                if data.get("mode") in AUTONOMOUS_MODES:
                    self.auto_mode = data["mode"]
                for key, attr in (("requests_used", "auto_requests_used"),
                                  ("requests_limit", "auto_requests_limit"),
                                  ("replies_used", "auto_replies_used"),
                                  ("replies_limit", "auto_replies_limit")):
                    if key in data:
                        setattr(self, attr, data[key])
                if data.get("last_status") in AUTONOMOUS_STATUSES:
                    self.auto_last_status = data["last_status"]
                if "last_reason" in data:
                    reason = data["last_reason"]
                    self.auto_last_reason = reason if (reason == "" or CODE_RE.fullmatch(reason)) else ""
            return True
        except (ValueError, TypeError, RecursionError):
            return False
