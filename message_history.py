"""Durable local message journal, independent of AI memory and session logs."""

from contextlib import closing
import json
import os
from pathlib import Path
import re
import sqlite3
from threading import RLock
import time
import uuid

import app_version
from ai_client import redact_secret
from privacy import HIDDEN_DATA, safe_history_text
from irc import ModerationEvent
from recent_context import (PERSONAL_REPLY_SECONDS, PERSONAL_REPLY_LIMIT, PUBLIC_CANDIDATE_LIMIT,
                            personal_reply, public_reply)

STATUSES = {"queued", "generating", "generated", "sent", "preview", "silent", "skipped",
            "cancelled", "error", "send_error", "delivery_unknown", "rejected"}
REFUND_STATUSES = ("delivery_unknown", "error", "send_error", "cancelled", "skipped", "generated", "generating", "queued")
FIELDS = ("channel", "viewer", "viewer_id", "model", "action", "reason", "question",
          "answer", "sent_text", "mode", "redemption_id")
SUMMARY = "seq, id, created, updated, kind, status, " + ", ".join(FIELDS)
SECRET_FIELDS = {"api_key", "ai_api_key", "access_token", "refresh_token", "authorization",
                 "client_secret", "password"}
_UUID_RE = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
_PROTOCOL_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,128}")
_NUMERIC_ID_RE = re.compile(r"[0-9]{1,30}")
_BARE_NUMBER_RE = re.compile(r"\d[\d-]{10,18}\d")


def _is_protocol_id(value):
    if not isinstance(value, str) or not value:
        return False
    if _UUID_RE.fullmatch(value):
        return True
    return bool(_PROTOCOL_ID_RE.fullmatch(value) and (any(c.isalpha() for c in value) or not _BARE_NUMBER_RE.fullmatch(value)))


def _is_numeric_id(value):
    return isinstance(value, str) and bool(_NUMERIC_ID_RE.fullmatch(value))
SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    session TEXT PRIMARY KEY, started REAL NOT NULL, version TEXT NOT NULL, commit_id TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS records (
    seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT NOT NULL UNIQUE,
    session TEXT NOT NULL, created REAL NOT NULL, updated REAL NOT NULL,
    kind TEXT NOT NULL, status TEXT NOT NULL,
    channel TEXT NOT NULL DEFAULT '', viewer TEXT NOT NULL DEFAULT '',
    viewer_id TEXT NOT NULL DEFAULT '', model TEXT NOT NULL DEFAULT '',
    action TEXT NOT NULL DEFAULT '', reason TEXT NOT NULL DEFAULT '',
    question TEXT NOT NULL DEFAULT '', answer TEXT NOT NULL DEFAULT '',
    sent_text TEXT NOT NULL DEFAULT '', mode TEXT NOT NULL DEFAULT '',
    context TEXT, search TEXT NOT NULL DEFAULT '', redemption_id TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS records_kind_seq ON records(kind, seq);
CREATE INDEX IF NOT EXISTS records_status_seq ON records(status, seq);
CREATE TABLE IF NOT EXISTS events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT, record_id TEXT NOT NULL,
    time REAL NOT NULL, status TEXT NOT NULL, note TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS events_record ON events(record_id, seq);
CREATE INDEX IF NOT EXISTS events_status_time_record ON events(status, time, record_id);
CREATE INDEX IF NOT EXISTS events_record_status_time ON events(record_id, status, time);
CREATE INDEX IF NOT EXISTS records_context_recipient ON records(channel COLLATE NOCASE, kind, status, viewer_id);
CREATE TABLE IF NOT EXISTS safety_events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT, time REAL NOT NULL, scenario TEXT NOT NULL,
    record_id TEXT, status TEXT NOT NULL, stage TEXT NOT NULL, reasons TEXT NOT NULL,
    ai_attempted INTEGER NOT NULL, model TEXT NOT NULL, seconds REAL, policy_version TEXT NOT NULL,
    http_attempts TEXT, twitch_attempted INTEGER, context_metadata TEXT
);
"""


class HistoryReadError(RuntimeError):
    pass


class MessageHistory:
    def __init__(self, root, *, secrets=(), clock=time.time, warn=None):
        self.path = Path(root) / "message-history.sqlite3"
        self.secrets = tuple(value for value in secrets if value)
        self.clock = clock
        self.session = uuid.uuid4().hex
        self._started = clock()
        self._commit_id = None
        self._lock = RLock()
        self._moderation_lock = RLock()
        self._moderation_flush_lock = RLock()
        self._moderations = []
        self._moderation_epoch = 0
        self._ready = False
        self.write_timeout = 2.0
        self._warned = False
        self.warn = warn or (lambda message: print(message, flush=True))

    def redact(self, value):
        if isinstance(value, str):
            for secret in self.secrets:
                value = redact_secret(value, secret)
            # Never retain obvious credentials echoed in chat or an error.
            return safe_history_text(re.sub(r"(?i)\b(?:bearer\s+|oauth:)[a-z0-9._~+/=-]+",
                          "[токен скрыт]", value))
        if isinstance(value, dict):
            return {safe_history_text(str(key)): "[секрет скрыт]" if str(key).casefold() in SECRET_FIELDS
                    else self.redact(item) for key, item in value.items()}
        if isinstance(value, (tuple, list)):
            return [self.redact(item) for item in value]
        return value

    @staticmethod
    def _has_redemption_id(connection):
        return any(row[1] == "redemption_id" for row in connection.execute("PRAGMA table_info(records)"))

    def _write(self, operation):
        # Return failure to the worker so intake can defer the redemption
        # without publishing an answer that cannot be reconciled.
        with self._lock:
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                if self._commit_id is None:
                    self._commit_id = app_version.build_id()
                with closing(sqlite3.connect(self.path, timeout=self.write_timeout)) as connection:
                    connection.row_factory = sqlite3.Row
                    connection.execute("PRAGMA synchronous=FULL")
                    if not self._ready:
                        connection.execute("PRAGMA journal_mode=WAL")
                        # executescript commits any pending transaction first. Start
                        # inside the script so DDL, migrations and data commit once.
                        connection.executescript("BEGIN IMMEDIATE;\n" + SCHEMA)
                        if not self._has_redemption_id(connection):
                            connection.execute("ALTER TABLE records ADD COLUMN redemption_id TEXT NOT NULL DEFAULT ''")
                        connection.execute("CREATE INDEX IF NOT EXISTS records_redemptions ON records(redemption_id,kind,status)")
                        connection.execute("CREATE INDEX IF NOT EXISTS records_by_session ON records(session,seq)")
                        columns = {row[1] for row in connection.execute('PRAGMA table_info(safety_events)')}
                        for name, definition in (('http_attempts', "TEXT"), ('twitch_attempted', 'INTEGER'), ('context_metadata', 'TEXT')):
                            if name not in columns:
                                connection.execute(f'ALTER TABLE safety_events ADD COLUMN {name} {definition}')
                    with connection:
                        if not self._ready:
                            connection.execute("INSERT OR IGNORE INTO sessions(session,started,version,commit_id) "
                                               "VALUES (?,?,?,?)", (self.session, self._started, app_version.VERSION,
                                                                     self._commit_id))
                        result = operation(connection)
                    self._ready = True
                self._warned = False
                return result
            except (OSError, sqlite3.Error, ValueError, TypeError):
                self._ready = False
                if not self._warned:
                    self._warned = True
                    try:
                        self.warn("История: не удалось сохранить запись. Проверьте папку с данными и свободное место.")
                    except (OSError, RuntimeError, ValueError):
                        pass
                return None

    @staticmethod
    def _search(values):
        return "\n".join(str(values.get(field, "")) for field in FIELDS).casefold()

    def _fields(self, values):
        redacted = self.redact(values)
        # Preserve verified Twitch protocol IDs so privacy card/phone regexes
        # never corrupt UUIDv4 redemption IDs or numeric viewer IDs.
        uid = values.get('viewer_id', '')
        if _is_numeric_id(uid):
            redacted['viewer_id'] = uid
        rid = values.get('redemption_id', '')
        if _is_protocol_id(rid):
            redacted['redemption_id'] = rid
        return redacted

    def _redact_context(self, context):
        redacted = self.redact(context)
        if not isinstance(context, dict) or not isinstance(redacted, dict):
            return redacted
        raw_conv = context.get("conversation")
        red_conv = redacted.get("conversation")
        if isinstance(raw_conv, list) and isinstance(red_conv, list) and len(raw_conv) == len(red_conv):
            for raw_item, red_item in zip(raw_conv, red_conv):
                if not isinstance(raw_item, dict) or not isinstance(red_item, dict):
                    continue
                for key in ("message_id", "reply_parent_id", "thread_id"):
                    val = raw_item.get(key)
                    if _is_protocol_id(val):
                        red_item[key] = val
                for key in ("user_id", "reply_parent_user_id"):
                    val = raw_item.get(key)
                    if _is_numeric_id(val):
                        red_item[key] = val
        return redacted

    def safety_event(self, scenario, review, *, record_id=None):
        """Only enumerated metadata; never candidate text or evaluator output."""
        from safety import REASON_NAMES
        if scenario not in {'reward', 'autonomous', 'preview'}:
            raise ValueError('Unknown safety scenario')
        if review.status not in {'allowed', 'local_allowed', 'blocked', 'error', 'cancelled'}:
            raise ValueError('Unknown safety status')
        stage = review.stage if review.stage in {'question', 'answer', 'ai_review', 'context_review', 'publication',
            'selector_request', 'selector_response', 'generator_request', 'generator_response',
            'review_request', 'review_response'} else 'answer'
        reasons = [code for code in review.reasons if code in REASON_NAMES]
        model = self.redact(review.model[:200]) if review.ai_attempted else ''
        def insert(connection):
            counts = tuple(review.http_attempts) if review.http_attempts is not None else None
            if counts is not None and (len(counts) != 3 or any(type(n) is not int or not 0 <= n <= 3 for n in counts)):
                raise ValueError('Invalid HTTP counters')
            metadata = {key: value for key, value in review.context_metadata
                        if key in {'reward_pairs', 'autonomous_replies', 'truncated'}
                        and type(value) in (int, bool) and 0 <= value <= 10}
            if scenario != 'reward':
                metadata.update({key: min(value, 65535) for key, value in review.context_metadata
                                 if key in {'new_messages', 'candidates', 'backoff', 'ttl_skips', 'quota_skips',
                                            'local_cards_enabled', 'local_direct', 'local_candidates',
                                            'plan_conversation', 'plan_basis', 'plan_links', 'plan_components'}
                                 and type(value) is int and value >= 0})
                metadata.update({key: min(value, 2_147_483_647) for key, value in review.context_metadata
                                 if key in {'selector_ms', 'generator_ms', 'review_ms', 'ttl_left_ms',
                                            'http_timeout_ms', 'basis_age_ms'}
                                 and type(value) is int and value >= 0})
                metadata.update({key: value for key, value in review.context_metadata
                                 if key in {'creative_used', 'ttl_limited'} and type(value) is int and value in (0, 1)})
                for key, value in review.context_metadata:
                    if (key == 'selector_model' and isinstance(value, str)
                            and 0 < len(value.strip()) <= 200
                            and not any(ord(ch) < 32 or 127 <= ord(ch) <= 159 for ch in value)):
                        metadata['selector_model'] = self.redact(value.strip())
            connection.execute('INSERT INTO safety_events(time,scenario,record_id,status,stage,reasons,ai_attempted,model,seconds,policy_version,http_attempts,twitch_attempted,context_metadata) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)',
                (self.clock(), scenario, record_id, review.status, stage, json.dumps(reasons),
                 int(review.ai_attempted), model, review.seconds, review.policy_version[:64],
                 json.dumps(counts) if counts is not None else None,
                  int(review.twitch_attempted) if review.twitch_attempted is not None else None,
                  json.dumps(metadata) if metadata else None))
            connection.execute('DELETE FROM safety_events WHERE seq NOT IN (SELECT seq FROM safety_events ORDER BY seq DESC LIMIT 200)')
        return self._write(insert)

    @staticmethod
    def _normalize_safety_row(row):
        item = dict(row)
        item['reasons'] = tuple(json.loads(item['reasons']))
        item['context_metadata'] = json.loads(item['context_metadata']) if item.get('context_metadata') is not None else None
        item['http_attempts'] = tuple(json.loads(item['http_attempts'])) if item.get('http_attempts') is not None else None
        item['twitch_attempted'] = bool(item['twitch_attempted']) if item.get('twitch_attempted') is not None else None
        # Older reward events wrote default zeros without a transport trace.
        # Correct the read view, preserving the database bytes unchanged.
        if item['scenario'] == 'reward' and item['http_attempts'] == (0, 0, 0) and item['context_metadata'] is None:
            item['http_attempts'] = None
            item['twitch_attempted'] = None
        return item

    def safety_recent(self, limit=20):
        def select(connection):
            if connection is None or not connection.execute("SELECT 1 FROM sqlite_master WHERE name='safety_events'").fetchone():
                return []
            return [self._normalize_safety_row(row) for row in connection.execute(
                'SELECT * FROM safety_events ORDER BY seq DESC LIMIT ?',
                (max(1, min(int(limit), 200)),))]
        return self._read(select)

    def add(self, kind, status, *, context=None, **values):
        if kind not in {"reward", "autonomous"} or status not in STATUSES:
            raise ValueError("Unknown history entry")
        record_id, now = uuid.uuid4().hex, self.clock()
        values = self._fields({field: str(values.get(field, "")) for field in FIELDS})
        if status == "silent" or values["action"] == "silent":
            context = None
        def insert(connection):
            stored_context = json.dumps(self._redact_context(context), ensure_ascii=False, allow_nan=False) if context is not None else None
            connection.execute(
                "INSERT INTO records (id, session, created, updated, kind, status, "
                + ", ".join(FIELDS) + ", context, search) VALUES ("
                + ",".join("?" for _ in range(8 + len(FIELDS))) + ")",
                (record_id, self.session, now, now, kind, status,
                 *(values[field] for field in FIELDS), stored_context, self._search(values)))
            connection.execute("INSERT INTO events(record_id, time, status, note) VALUES (?, ?, ?, ?)",
                               (record_id, now, status, values["reason"]))
            return record_id
        return self._write(insert)

    def update(self, record_id, status, *, context=None, **values):
        if not record_id:
            return None
        if status not in STATUSES:
            raise ValueError("Unknown history status")
        values = self._fields({key: str(value) for key, value in values.items() if key in FIELDS})
        now = self.clock()

        def update(connection):
            row = connection.execute("SELECT * FROM records WHERE id=?", (record_id,)).fetchone()
            if row is None:
                return None
            # A NOTICE can arrive during drain or while a success write waits for SQLite.
            # Do not let a later optimistic update resurrect a disputed publication.
            if row["status"] in ("delivery_unknown", "send_error") and status not in ("delivery_unknown", "send_error"):
                return record_id
            merged = {**dict(row), **values}
            # A late AI result can be retained after cancellation, but cannot
            # turn a cancelled request back into a candidate for delivery.
            new_status = row["status"] if status == "generated" and row["status"] in {
                "cancelled", "skipped", "error", "send_error", "rejected"} else status
            if merged["action"] == "silent":
                new_status = "silent"
            stored_context = row["context"]
            if context is not None:
                stored_context = json.dumps(self._redact_context(context), ensure_ascii=False, allow_nan=False)
            if (new_status in ("silent", "rejected", "error") or merged["action"] == "silent"
                    or (row["kind"] == "autonomous" and new_status in ("skipped", "cancelled"))
                    or values.get("reason") == "moderation_cancelled"):
                stored_context = None
            connection.execute(
                "UPDATE records SET status=?, updated=?, "
                + ", ".join(field + "=?" for field in FIELDS) + ", context=?, search=? WHERE id=?",
                (new_status, now, *(merged[field] for field in FIELDS), stored_context,
                 self._search(merged), record_id))
            connection.execute("INSERT INTO events(record_id, time, status, note) VALUES (?, ?, ?, ?)",
                               (record_id, now, status, values.get("reason", "")))
            return record_id
        return self._write(update)

    def _read(self, operation, cancel=None):
        if not self.path.exists():
            return operation(None)
        try:
            with closing(sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro",
                                         uri=True, timeout=2)) as connection:
                connection.row_factory = sqlite3.Row
                if cancel is not None:
                    connection.set_progress_handler(lambda: int(cancel.is_set()), 1000)
                # A rolled-back first write can leave an empty SQLite file.
                if not connection.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone():
                    return operation(None)
                return operation(connection)
        except (OSError, sqlite3.Error, ValueError, TypeError) as exc:
            raise HistoryReadError("Не удалось прочитать историю. Проверьте папку с данными; исходный файл сохранён.") from exc

    def defer_reward(self, channel, redemption_id, record_id="", status="error"):
        """Only protocol identifiers and outcome, never the question or credentials."""
        if not (_is_protocol_id(redemption_id) or re.fullmatch("[0-9a-f]{32}", record_id or "")):
            raise OSError("Не удалось сохранить идентификатор награды.")
        directory = self.path.parent / ".reward-recovery"
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / (uuid.uuid4().hex + ".json")
        temp = path.with_suffix(".tmp")
        with temp.open("x", encoding="utf-8") as file:
            json.dump([channel, redemption_id, record_id, status], file)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temp, path)

    def recover_rewards(self):
        """Reconcile interrupted writes on worker startup, without replaying chat."""
        directory = self.path.parent / ".reward-recovery"
        if not directory.is_dir():
            return
        try:
            pending = []
            for path in directory.glob("*.json"):
                try:
                    pending.append((path.stat().st_mtime_ns, path))
                except FileNotFoundError:
                    continue  # Another worker has already reconciled it.
        except OSError:
            self.warn("История: не удалось прочитать резервные записи. Проверьте возвраты вручную.")
            return
        for _, path in sorted(pending):
            try:
                channel, rid, record, status = json.loads(path.read_text(encoding="utf-8"))
                if not all(isinstance(s, str) for s in (channel, rid, record, status)):
                    raise ValueError()
                if status not in ("error", "cancelled", "send_error", "delivery_unknown", "sent"):
                    raise ValueError()
                if record and re.fullmatch("[0-9a-f]{32}", record):
                    result = self.update(record, status, reason="Статус восстановлен после сбоя записи истории.")
                elif _is_protocol_id(rid):
                    exists = self._read(lambda c: c is not None and c.execute(
                        "SELECT 1 FROM records WHERE kind='reward' AND redemption_id=? AND channel=?",
                        (rid, channel)).fetchone())
                    result = exists or self.add("reward", "error", channel=channel, redemption_id=rid,
                                                reason="История была недоступна при приёме. Ответ не отправлен.")
                else:
                    raise ValueError()
                if result:
                    path.unlink(missing_ok=True)
                else:
                    break
            except (OSError, ValueError, TypeError, HistoryReadError):
                self.warn("История: не удалось восстановить запись. Проверьте возвраты вручную.")

    def recent_redemption_ids(self, limit=1000):
        """Return unique IDs oldest first, for FIFO eviction by RewardListener."""
        def select(connection):
            if connection is None or limit <= 0 or not self._has_redemption_id(connection):
                return []
            ids = {}
            for row in connection.execute("SELECT redemption_id FROM records WHERE kind='reward' "
                                          "AND redemption_id!='' ORDER BY seq DESC"):
                ids[row[0]] = None
                if len(ids) >= limit:
                    break
            return list(reversed(ids))
        return self._read(select)

    def page(self, *, kind="", status="", search="", before=None, limit=50, cancel=None, session=""):
        limit = max(1, min(int(limit), 100))
        clauses, args = [], []
        if session:
            clauses.append("session=?")
            args.append(session)
        if kind:
            clauses.append("kind=?")
            args.append(kind)
        if status == "not_sent":
            clauses.append("status IN ('queued', 'generated', 'generating', 'skipped', 'cancelled')")
        elif status == "errors":
            clauses.append("status IN ('error', 'send_error', 'delivery_unknown')")
        elif status == "refund_check":
            clauses.append("kind='reward' AND status IN (" + ",".join("?" for _ in REFUND_STATUSES) + ")")
            args.extend(REFUND_STATUSES)
        elif status:
            clauses.append("status=?")
            args.append(status)
        if re.fullmatch(r"id:[0-9a-f]{32}", search.strip(), re.IGNORECASE):
            clauses.append("id=?")
            args.append(search.strip()[3:].lower())
        elif search.strip():
            clauses.append("instr(search, ?) > 0")
            args.append(search.strip().casefold())
        if before is not None:
            clauses.append("seq < ?")
            args.append(int(before))

        def select(connection):
            if connection is None:
                return {"rows": [], "more": False}
            has_redemption = self._has_redemption_id(connection)
            query_clauses = list(clauses)
            if status == "refund_check" and has_redemption:
                query_clauses.append(
                    "(redemption_id='' OR NOT EXISTS (SELECT 1 FROM records delivered "
                    "WHERE delivered.kind='reward' AND delivered.redemption_id=records.redemption_id "
                    "AND delivered.status='sent'))")
                query_clauses.append(
                    "(redemption_id='' OR NOT EXISTS (SELECT 1 FROM records newer "
                    "WHERE newer.kind='reward' AND newer.redemption_id=records.redemption_id "
                    "AND newer.seq > records.seq))")
            query_where = " WHERE " + " AND ".join(query_clauses) if query_clauses else ""
            columns = SUMMARY if has_redemption else SUMMARY.replace("redemption_id", "'' AS redemption_id")
            # The dashboard asks for a single latest publication. Preserve seq
            # pagination in the archive, including databases without event rows.
            order = "seq DESC"
            if session and status == "sent" and limit == 1 and before is None and connection.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='events'").fetchone():
                order = ("COALESCE((SELECT MAX(e.seq) FROM events e WHERE e.record_id=records.id "
                         "AND e.status='sent'),0) DESC, seq DESC")
            rows = [dict(row) for row in connection.execute(
                "SELECT " + columns + " FROM records" + query_where + " ORDER BY " + order + " LIMIT ?",
                (*args, limit + 1))]
            return {"rows": rows[:limit], "more": len(rows) > limit}
        return self._read(select, cancel)

    def sessions(self, *, limit=50, cancel=None):
        limit = max(1, min(int(limit), 200))
        def select(connection):
            if connection is None:
                return []
            if not connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='records'").fetchone():
                return []
            has_sessions = connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='sessions'").fetchone()
            if has_sessions:
                rows = connection.execute("""
                    SELECT r.session AS session,
                           COALESCE(s.started, MIN(r.created)) AS started,
                           COALESCE(s.version, '') AS version,
                           COALESCE(s.commit_id, '') AS commit_id,
                           COUNT(*) AS count,
                           MAX(r.seq) AS last_seq
                    FROM records r
                    LEFT JOIN sessions s ON s.session = r.session
                    GROUP BY r.session
                    ORDER BY last_seq DESC
                    LIMIT ?
                """, (limit,))
            else:
                rows = connection.execute("""
                    SELECT session, MIN(created) AS started, '' AS version, '' AS commit_id,
                           COUNT(*) AS count, MAX(seq) AS last_seq
                    FROM records
                    GROUP BY session
                    ORDER BY last_seq DESC
                    LIMIT ?
                """, (limit,))
            return [dict(row) for row in rows]
        return self._read(select, cancel)

    def detail(self, record_id, *, cancel=None):
        def select(connection):
            if connection is None:
                return None
            row = connection.execute("SELECT * FROM records WHERE id=?", (record_id,)).fetchone()
            if row is None:
                return None
            result = dict(row)
            result.setdefault("redemption_id", "")
            rid = result["redemption_id"]
            if result["kind"] == "reward" and rid and self._has_redemption_id(connection):
                result["redemption_delivered"] = bool(connection.execute(
                    "SELECT 1 FROM records WHERE kind='reward' AND redemption_id=? AND status='sent' LIMIT 1",
                    (rid,),
                ).fetchone())
            else:
                result["redemption_delivered"] = result["status"] == "sent"
            result["context"] = json.loads(result["context"]) if result["context"] else None
            result["events"] = [dict(event) for event in connection.execute(
                "SELECT time, status, note FROM events WHERE record_id=? ORDER BY seq", (record_id,))]
            if connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='safety_events'").fetchone():
                result["safety_events"] = [
                    self._normalize_safety_row(item) for item in connection.execute(
                        "SELECT * FROM safety_events WHERE record_id=? ORDER BY seq", (record_id,))
                ]
            else:
                result["safety_events"] = []
            return result
        return self._read(select, cancel)

    def recent_personal_replies(self, channel, login, user_id, now):
        return self._read_publications(channel, now, recipient=(login, user_id))

    def recent_public_replies(self, channel, now):
        return self._read_publications(channel, now)

    def note_moderation(self, channel, event):
        """Fence context reads immediately, without doing IO in the IRC loop."""
        channel = channel.casefold()
        with self._moderation_lock:
            self._moderation_epoch += 1
            now = self.clock()
            # Bound memory if storage remains unavailable under a moderation
            # flood. Coalesce to a conservative channel clear, never a user ban.
            if len(self._moderations) >= 1024:
                channels = {entry[1] for entry in self._moderations} | {channel}
                self._moderations = [(self._moderation_epoch, name, now, ModerationEvent('all'))
                                     for name in channels]
            else:
                self._moderations.append((self._moderation_epoch, channel, now, event))

    def flush_moderation(self):
        """Persist exclusion events in a worker; retain the fence on failure."""
        with self._moderation_flush_lock:
            with self._moderation_lock:
                batch = tuple(self._moderations)
            if not batch:
                return True

            def invalidate(connection):
                for _, channel, now, event in batch:
                    # Only publications still eligible when moderation arrived
                    # need marking. Later publications by this user stay valid.
                    for row in self._publication_rows(connection, channel, now, limit=-1):
                        affected = event.kind in ('all', 'uncertain')
                        try:
                            context = json.loads(row['context']) if row['context'] else {}
                            conversation = context.get('conversation', [])
                            if not affected:
                                affected = any(event.affects(item) for item in conversation if isinstance(item, dict))
                            if not affected and event.kind == 'user':
                                ids = {item.get('user_id') for item in conversation if isinstance(item, dict)
                                       and item.get('sequence') in context.get('basis', [])
                                       and item.get('author', '').casefold() == row['viewer'].casefold()
                                       and item.get('user_id')}
                                saved_id = row['viewer_id'] or (next(iter(ids)) if len(ids) == 1 else '')
                                affected = (saved_id == event.user_id if event.user_id else
                                            row['viewer'].casefold() == event.login)
                        except (ValueError, TypeError, AttributeError):
                            # Damaged provenance cannot establish independence
                            # from a deleted scene. Keep the archive, omit context.
                            affected = True
                        if affected:
                            connection.execute("INSERT INTO events(record_id,time,status,note) VALUES (?,?,'context_invalidated','moderation_cancelled')",
                                               (row['record_id'], now))
                return True

            if self._write(invalidate) is None:
                return False
            tickets = {entry[0] for entry in batch}
            with self._moderation_lock:
                self._moderations = [entry for entry in self._moderations if entry[0] not in tickets]
            return True

    @staticmethod
    def _publication_rows(connection, channel, now, recipient=None, *, limit=None):
        # Narrow by the existing sent-event window before loading any JSON.
        # Legacy rows without viewer_id still pass through the original basis
        # validation, including ID-based matching after a login change.
        kind_filter = "r.kind='autonomous'" if recipient is not None else "r.kind IN ('autonomous', 'reward')"
        identity, identity_args = "", ()
        if recipient is not None:
            login, user_id = recipient
            if user_id:
                identity, identity_args = " AND (r.viewer_id=? OR r.viewer_id='')", (user_id,)
            else:
                identity, identity_args = " AND r.viewer_id='' AND r.viewer=? COLLATE NOCASE", (login,)
        if limit is None:
            limit = PUBLIC_CANDIDATE_LIMIT if recipient is None else -1
        start = now - PERSONAL_REPLY_SECONDS
        return connection.execute("""
            WITH candidates AS (
                SELECT r.id AS record_id, r.seq, r.kind, r.viewer, r.viewer_id, r.sent_text,
                       CASE WHEN r.kind='autonomous' THEN r.context ELSE NULL END AS context,
                       r.mode, r.channel,
                       (SELECT MIN(first.time) FROM events first
                        WHERE first.record_id=r.id AND first.status='sent') AS sent_at
                FROM records r
                WHERE """ + kind_filter + """ AND r.status='sent' AND r.mode!='preview'
                      AND r.reason!='moderation_cancelled'
                      AND NOT EXISTS (SELECT 1 FROM events invalid
                                      WHERE invalid.record_id=r.id AND invalid.status='context_invalidated')
                      AND r.channel=? COLLATE NOCASE """ + identity + """
                      AND r.id IN (SELECT record_id FROM events
                                   WHERE status='sent' AND time BETWEEN ? AND ?)
            )
            SELECT * FROM candidates WHERE sent_at BETWEEN ? AND ?
            ORDER BY sent_at DESC, seq DESC LIMIT ?
            """, (channel, *identity_args, start, now, start, now, limit))

    def _read_publications(self, channel, now, recipient=None):
        """Read successful publications by sent-event time, including older schemas.

        Existing autonomous records may lack viewer_id: derive it only from the
        selected basis authored by the actual tagged recipient, never mentions.
        No schema migration, prompts, profiles or full conversations are returned.
        """
        with self._moderation_lock:
            epoch = self._moderation_epoch
            if any(entry[1] == channel.casefold() for entry in self._moderations):
                return []
        def select(connection):
            if connection is None:
                return []
            rows = self._publication_rows(connection, channel, now, recipient)
            result = []
            for row in rows:
                try:
                    context = json.loads(row["context"]) if row["context"] else {}
                    basis = context.get("basis", [])
                    conversation = context.get("conversation", [])
                    if any(isinstance(item, dict) and any(item.get(key) == HIDDEN_DATA
                           for key in ("message_id", "user_id", "thread_id", "reply_parent_id", "reply_parent_user_id"))
                           for item in conversation):
                        # Older privacy masks destroyed the link to IRC moderation.
                        continue
                    anchors = [item for item in conversation
                               if isinstance(item, dict) and item.get("sequence") in basis]
                    ids = {item.get("user_id") for item in anchors
                           if item.get("author", "").casefold() == row["viewer"].casefold() and item.get("user_id")}
                    saved_id = row["viewer_id"] or (next(iter(ids)) if len(ids) == 1 else "")
                    # Ambiguous identities in a damaged/legacy record are never login fallback.
                    if len(ids) > 1 or (row["viewer_id"] and ids and ids != {row["viewer_id"]}):
                        continue
                    candidate = {"source": row["kind"], "status": "sent", "mode": row["mode"],
                                 "channel": row["channel"], "time": row["sent_at"], "text": row["sent_text"],
                                 "target": row["viewer"], "user_id": saved_id, "basis_messages": anchors}
                    public = public_reply(candidate, now, channel=channel)
                    if public and (recipient is None or personal_reply(candidate, *recipient, now, channel=channel)):
                        candidate["basis_messages"] = public["basis_messages"]
                        saved_mids = tuple(
                            mid for item in conversation
                            if isinstance(item, dict) and _is_protocol_id(mid := item.get("message_id", ""))
                        )
                        candidate = self.redact(candidate)
                        candidate["user_id"] = saved_id
                        candidate["record_id"] = row["record_id"]
                        candidate["source_rows"] = tuple(
                            {"author": item.get("author", ""), "user_id": item.get("user_id", "")}
                            for item in conversation if isinstance(item, dict))
                        if saved_mids:
                            candidate["source_message_ids"] = saved_mids
                        result.append(candidate)
                        if recipient is not None and len(result) >= PERSONAL_REPLY_LIMIT:
                            break
                except (ValueError, TypeError, AttributeError):
                    continue
            return result
        result = self._read(select)
        with self._moderation_lock:
            return result if epoch == self._moderation_epoch else []
