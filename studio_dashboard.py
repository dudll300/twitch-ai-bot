"""Live session dashboard. Background history reads never touch Qt widgets."""
from queue import Queue, Empty
from threading import Event, Thread
from datetime import datetime

from PySide6.QtCore import QTimer, Signal, Qt
from PySide6.QtWidgets import QWidget, QVBoxLayout, QHBoxLayout, QPushButton, QGridLayout, QListWidgetItem

from message_history import MessageHistory
from safety import REASON_NAMES
from ui_widgets import card, label, scroll_page, ScrollPlainTextEdit, Disclosure, ResponsiveColumns
from ui_widgets import panel_badge, ScrollListWidget, SessionRefresh, NoWheelComboBox
from studio_rows import OrbitRowDelegate
from studio_auth import AuthNotificationBanner


from ui_widgets import StudioButton as QPushButton

AUTO_STATUS_NAMES = {
    "settings": "настройки обновлены",
    "pending": "проверка AI",
    "silent": "промолчал",
    "preview": "предпросмотр",
    "published": "отправлено",
    "skipped": "пропущено",
    "error": "ошибка",
}
AUTO_WAIT_NAMES = {
    "disabled": "Режим выключен",
    "settings_invalid": "Ошибка настроек",
    "quota_storage_error": "Ошибка счётчика квот",
    "disconnected": "Нет связи с чатом",
    "paid_priority": "Приоритет у награды",
    "quota_exhausted": "Лимит AI исчерпан",
    "publication_quota_exhausted": "Лимит реплик исчерпан",
    "pause": "Пауза после реплики",
    "waiting_next_check": "Пауза между проверками",
    "no_messages": "Ждёт новых сообщений",
    "min_messages": "Мало сообщений",
    "min_authors": "Ждёт других авторов",
    "settling": "Ждёт паузу в разговоре",
    "checking": "Идёт проверка AI",
    "ready": "Готов к проверке",
}
AUTO_REASON_NAMES = {
    **REASON_NAMES,
    "answer": "ответ",
    "reaction": "реакция",
    "joke": "шутка",
    "question": "вопрос",
    "no_reason": "нет повода",
    "offtopic": "вне темы",
    "streamer_request": REASON_NAMES["selector_streamer_request"],
    "already_answered": "вопрос уже закрыт",
    "insufficient_context": "мало контекста",
    "repeated_reply": "повтор недавней реплики",
    "stale_context": "повод устарел",
}

class Dashboard(QWidget):
    history_requested = Signal()
    settings_requested = Signal()
    test_requested = Signal()
    setup_requested = Signal()
    autonomy_requested = Signal()
    autonomy_mode_changed = Signal(str)

    def __init__(self, root):
        super().__init__()
        self.store = MessageHistory(root)
        self.session = ""
        self._loading = False
        self._closed = Event()
        self._cancel = Event()
        self._events = Queue()
        self._signature = None
        self._syncing_participation = False
        self._auto_settings = None
        self._last_state = None
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(20)
        self.setup_card, setup = card("Готовы к первому эфиру?", "Подключите Twitch и проверьте первый ответ.")
        button = QPushButton("Настроить подключения")
        button.setProperty("variant", "primary")
        button.clicked.connect(self.setup_requested.emit)
        setup.addWidget(button, 0, Qt.AlignLeft)
        layout.addWidget(self.setup_card)
        self.auth_hint = AuthNotificationBanner()
        layout.addWidget(self.auth_hint)
        conversation, box = card("Разговор с ботом")
        box.setContentsMargins(0, 0, 0, 0)
        box.setSpacing(0)
        self.conversation_state = label("На паузе", "historyStatus")
        panel_badge(box, self.conversation_state)
        self.conversation = ScrollListWidget()
        self.conversation.setProperty("presentation", "rows")
        self.conversation.setItemDelegate(OrbitRowDelegate(self.conversation, "chat"))
        self.conversation.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.conversation.setAccessibleName("Вопросы и ответы текущей сессии")
        self.conversation.setMinimumHeight(240)
        self.conversation.setMaximumHeight(340)
        self.conversation.setSelectionMode(ScrollListWidget.NoSelection)
        self.chat_empty = label("Пока тихо. Здесь появятся вопросы через награду и реплики бота в этом запуске.", "muted", True)
        empty_box = QWidget()
        empty_layout = QVBoxLayout(empty_box)
        empty_layout.setContentsMargins(24, 32, 24, 32)
        empty_layout.addWidget(self.chat_empty)
        self.empty_conversation = empty_box
        box.addWidget(empty_box)
        box.addWidget(self.conversation, 1)
        participation = QWidget()
        part_outer = QVBoxLayout(participation)
        part_outer.setContentsMargins(20, 14, 20, 14)
        part_outer.setSpacing(8)
        row = QHBoxLayout()
        row.setSpacing(8)
        copy = QVBoxLayout()
        copy.setSpacing(3)
        self.participation_title = label("Участие выключено", "caption")
        self.participation_hint = label("Вопросы через награды остаются доступны", "muted", True)
        copy.addWidget(self.participation_title)
        copy.addWidget(self.participation_hint)
        row.addLayout(copy, 1)
        self.auto_mode_control = NoWheelComboBox()
        self.auto_mode_control.addItem("Выкл", "off")
        self.auto_mode_control.addItem("Предпросмотр", "preview")
        self.auto_mode_control.addItem("Публикация", "publish")
        self.auto_mode_control.setSizeAdjustPolicy(NoWheelComboBox.AdjustToContents)
        self.auto_mode_control.setMinimumContentsLength(0)
        self.auto_mode_control.setAccessibleName("Быстрый режим самостоятельных реплик")
        self.auto_mode_control.currentIndexChanged.connect(self._auto_mode_selected)
        row.addWidget(self.auto_mode_control)
        button = QPushButton("Настроить")
        button.setProperty("variant", "quiet")
        button.clicked.connect(self.autonomy_requested.emit)
        row.addWidget(button)
        part_outer.addLayout(row)
        self.participation_quota = label("", "muted", True)
        self.participation_quota.setTextFormat(Qt.PlainText)
        part_outer.addWidget(self.participation_quota)
        box.addWidget(participation)
        self.feed = ScrollPlainTextEdit(self)
        self.feed.setReadOnly(True)
        self.feed.hide()
        reply, reply_box = card("Последняя реплика")
        self.reply_time = label("—", "muted")
        panel_badge(reply_box, self.reply_time)
        self.reply_origin = label("Ждём первый опубликованный ответ", "caption", True)
        self.reply_question = label("", "muted", True)
        self.last_reply = label("Разговор начнётся с первого вопроса.", "reply", True)
        self.last_reply.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.reply_meta = label("", "muted", True)
        for value in (self.reply_origin, self.reply_question, self.last_reply, self.reply_meta):
            value.setTextFormat(Qt.PlainText)
            reply_box.addWidget(value)
        button = QPushButton("Открыть историю")
        button.setProperty("variant", "quiet")
        button.clicked.connect(self.history_requested.emit)
        reply_box.addWidget(button, 0, Qt.AlignRight)
        queue, queue_box = card("Дальше в очереди")
        self.queue_count = label("0", "eyebrow")
        panel_badge(queue_box, self.queue_count)
        self.processing = label("Ожидание новых вопросов", "caption", True)
        self.queue_summary = label("Очередь пуста. Следующий вопрос появится после активации награды.", "muted", True)
        queue_box.addWidget(self.processing)
        queue_box.addWidget(self.queue_summary)
        states, state_box = card("Подключения")
        state_box.setSpacing(8)
        self.states, self.metrics = {}, {}
        for key, name in (("chat", "Чат Twitch"), ("eventsub", "Получение наград"), ("ai", "Последний запрос AI")):
            line = QHBoxLayout()
            line.addWidget(label(name, "muted"), 1)
            value = label("Ещё не проверено", "caption", True)
            line.addWidget(value, 1)
            self.states[key] = value
            state_box.addLayout(line)
        for key in ("questions", "answers", "queue"):
            self.metrics[key] = label("0", "statValue")
            self.metrics[key].setParent(self)
            self.metrics[key].hide()
        inspector, box = card("Сохранённые настройки")
        self.inspector_title = box.title_label
        self.inspector_values = {}
        for key, title in (("channel", "Канал"), ("model", "Модель ответов"), ("reward", "Награда"), ("autonomous", "Самостоятельные реплики"), ("context", "Знания канала")):
            line = QHBoxLayout()
            line.addWidget(label(title, "muted"), 1)
            value = label("—", "caption", True)
            self.inspector_values[key] = value
            line.addWidget(value, 1)
            box.addLayout(line)
        self.connection_pill = label("Остановлен", "caption", True)
        box.addWidget(self.connection_pill)
        for text, signal in (("Настройки подключения", self.settings_requested), ("Проверить ответ", self.test_requested)):
            button = QPushButton(text)
            button.clicked.connect(signal.emit)
            box.addWidget(button, 0, Qt.AlignLeft)
        right = QWidget()
        right_box = QVBoxLayout(right)
        right_box.setContentsMargins(0, 0, 0, 0)
        right_box.setSpacing(14)
        right_box.addWidget(reply)
        right_box.addWidget(queue)
        right_box.addWidget(states)
        right_box.addWidget(Disclosure("Настройки сессии", inspector))
        right_box.addStretch()
        left = QWidget()
        left_box = QVBoxLayout(left)
        left_box.setContentsMargins(0, 0, 0, 0)
        left_box.setSpacing(14)
        left_box.addWidget(conversation)
        left_box.addStretch()
        layout.addWidget(ResponsiveColumns(left, right, threshold=850, ratios=(1, 1)))
        self.log = ScrollPlainTextEdit()
        self.log.setObjectName("activityLog")
        self.log.setReadOnly(True)
        self.log.setMinimumHeight(180)
        self.log.setAccessibleName("Технический журнал работы")
        self.log.document().setMaximumBlockCount(2000)
        layout.addWidget(Disclosure("Технический журнал", self.log))
        self.scroll = scroll_page(page)
        outer.addWidget(self.scroll)
        self.session_refresh = SessionRefresh(self, 1500, self.refresh)
        self._poll = QTimer(self)
        self._poll.setInterval(100)
        self._poll.timeout.connect(self._drain)

    def showEvent(self, event):
        super().showEvent(event)
        if not self._closed.is_set():
            self.session_refresh.shown()

    def hideEvent(self, event):
        self.session_refresh.stop()
        self._cancel_read()
        super().hideEvent(event)

    def _cancel_read(self):
        self._cancel.set()
        self._poll.stop()
        self._loading = False
        self._events = Queue()

    def reveal_auth(self):
        if self.auth_hint.isVisible():
            self.scroll._manual_scroll()
            self.scroll.ensureWidgetVisible(self.auth_hint, 0, 16)

    @staticmethod
    def _state_label(widget, text, state):
        if widget.text() != text:
            widget.setText(text)
        if widget.property("state") != state:
            widget.setProperty("state", state)
            widget.style().unpolish(widget)
            widget.style().polish(widget)

    def update_state(self, state):
        self._last_state = state
        if state.session != self.session:
            self._cancel_read()
            self._signature = None
            self.feed.clear()
            self.conversation.clear()
            self.last_reply.setText("Пока без реплик. Первый ответ появится здесь после отправки в чат.")
            self.reply_meta.clear()
            self.reply_question.clear()
            self.reply_time.setText("—")
            self.reply_origin.setText("Ждём первый опубликованный ответ")
        self.session = state.session
        captions = {"unknown": "Ещё не проверено", "connecting": "Подключение…", "ready": "Подключено", "disconnected": "Связь прервана", "error": "Ошибка"}
        for key in ("chat", "eventsub"):
            value = getattr(state, key)
            self._state_label(self.states[key], captions.get(value, "Ещё не проверено"),
                              "sent" if value == "ready" else "error" if value in ("error", "disconnected") else "idle")
        ai = {"unknown": "Ещё не проверен", "pending": "Получаем ответ…", "success": "Последний запрос успешен", "error": "Ошибка последнего запроса", "cancelled": "Запрос отменён до отправки"}
        suffix = " · " + state.ai_model if state.ai_model else ""
        if state.ai_time and state.ai in ("success", "error"):
            try:
                suffix += " · " + datetime.fromtimestamp(state.ai_time).strftime("%H:%M:%S")
            except (ValueError, OverflowError, OSError):
                pass
        self._state_label(self.states["ai"], ai.get(state.ai, "Ещё не проверен") + suffix,
                          "sent" if state.ai == "success" else "error" if state.ai == "error" else "idle")
        for key in self.metrics:
            self.metrics[key].setText(str(getattr(state, key)))
        self.processing.setText("Обрабатывается вопрос" if state.processing else "Ожидание новых вопросов")
        self.conversation_state.setText("В эфире" if state.process == "running" or state.chat == "ready" else "На паузе")
        self.queue_count.setText(str(state.queue))
        self.queue_summary.setText(f"Вопросов в ожидании: {state.queue}. Награды обрабатываются по порядку."
                                   if state.queue else "Очередь пуста. Следующий вопрос появится после активации награды.")
        self._refresh_participation_summary()

    def refresh(self):
        if self._loading or self._closed.is_set() or not self.session or not self.isVisible():
            return
        self._loading = True
        self._cancel = Event()
        session, output, cancel, store = self.session, self._events, self._cancel, self.store
        def read():
            if cancel.is_set():
                return
            try:
                result = store.page(session=session, limit=12, cancel=cancel)["rows"]
                if cancel.is_set():
                    return
                latest = store.page(session=session, status="sent", limit=1, cancel=cancel)["rows"]
                output.put((session, result, "", latest[0] if latest else None))
            except Exception:
                output.put((session, [], "Не удалось прочитать историю. Проверьте папку с данными."))
        Thread(target=read, daemon=True).start()
        self._poll.start()

    def _drain(self):
        try:
            event = self._events.get_nowait()
            session, rows, error = event[:3]
        except Empty:
            return
        if session != self.session or self._closed.is_set():
            return
        self._loading = False
        self._poll.stop()
        if self._signature == event:
            return
        self._signature = event
        names = {"sent": "Отправлено", "preview": "Предпросмотр", "generating": "Готовится", "generated": "Подготовлено", "silent": "Промолчал", "skipped": "Пропущено", "cancelled": "Отменено", "error": "Ошибка", "send_error": "Ошибка отправки", "rejected": "Отклонено"}
        text = error or "\n\n".join(names.get(row["status"], row["status"]) + (" · @" + row["viewer"] if row["viewer"] else "") + "\n" + (row["sent_text"] or row["answer"] or row["reason"] or "Ожидание результата…") for row in rows)
        sent = event[3] if len(event) > 3 else next((row for row in rows if row["status"] == "sent" and row["sent_text"]), None)
        if sent:
            self.last_reply.setText(sent["sent_text"])
            self.reply_meta.setText("В чат Twitch" + (" · @" + sent["viewer"] if sent["viewer"] else ""))
            self.reply_origin.setText((sent.get("viewer") or "Twitch AI Bot") + (" · вопрос через награду" if sent.get("kind") == "reward" else " · самостоятельная реплика"))
            self.reply_question.setText(sent.get("question", ""))
            if sent.get("created"):
                self.reply_time.setText(datetime.fromtimestamp(sent["created"]).strftime("%H:%M"))
        bar = self.feed.verticalScrollBar()
        position = bar.value()
        self.feed.setPlainText(text)
        bar.setValue(position)
        position = self.conversation.verticalScrollBar().value()
        self.conversation.clear()
        for row in reversed(rows):
            if row.get("question"):
                item = QListWidgetItem(row.get("viewer") or "Зритель")
                item.setData(Qt.UserRole + 1, dict(author=row.get("viewer") or "Зритель", body=row["question"]))
                self.conversation.addItem(item)
            body = row["sent_text"] if row["status"] == "sent" else row["answer"] or row["reason"]
            if body:
                item = QListWidgetItem(body)
                author = "Twitch AI Bot" if row["status"] == "sent" else "Twitch AI Bot · " + names.get(row["status"], row["status"])
                item.setData(Qt.UserRole + 1, dict(author=author, body=body, bot=row["status"] == "sent"))
                self.conversation.addItem(item)
        self.conversation.verticalScrollBar().setValue(position)
        self.empty_conversation.setVisible(not self.conversation.count())
        self.chat_empty.setText(error or "Пока тихо. Здесь появятся вопросы через награду и реплики бота в этом запуске.")
        self.conversation.setVisible(bool(self.conversation.count()))

    def _auto_mode_selected(self, *_):
        if self._syncing_participation:
            return
        choice = self.auto_mode_control.currentData()
        if choice in ("off", "preview", "publish"):
            self.autonomy_mode_changed.emit(choice)

    def _refresh_participation_summary(self):
        state = self._last_state
        settings = self._auto_settings
        if state is not None and state.auto_known:
            line = (f"AI-запросы за час: {state.auto_requests_used} / {state.auto_requests_limit} · "
                    f"Реплики: {state.auto_replies_used}/{state.auto_replies_limit}")
            if wait_text := AUTO_WAIT_NAMES.get(state.auto_wait_reason):
                line += f" · {wait_text}"
            if state.auto_last_status:
                status_text = AUTO_STATUS_NAMES.get(state.auto_last_status, state.auto_last_status)
                reason_text = AUTO_REASON_NAMES.get(state.auto_last_reason, "") if state.auto_last_reason else ""
                line += f"\nПоследнее решение: {status_text}" + (f" · {reason_text}" if reason_text else "")
            self.participation_quota.setText(line)
        elif settings is not None:
            self.participation_quota.setText(
                f"Лимиты: до {settings.request_hourly_limit} AI-запросов и до {settings.hourly_limit} реплик в час")
        else:
            self.participation_quota.clear()

    def update_participation(self, settings, *, active_text=None):
        self._auto_settings = settings
        self.participation_title.setText(
            f"Режим бота: {active_text}" if active_text is not None else
            ("Участие включено" if settings.enabled else "Участие выключено"))
        self.participation_hint.setText(
            ("Сохранено: " if active_text is not None else "") +
            (("Предпросмотр" if settings.mode == "preview" else "Публикация в чат")
             if settings.enabled else "Выключены")
            + f" · до {settings.hourly_limit} реплик в час")
        choice = "off" if not settings.enabled else settings.mode
        index = self.auto_mode_control.findData(choice)
        if index >= 0 and self.auto_mode_control.currentIndex() != index:
            self._syncing_participation = True
            try:
                self.auto_mode_control.setCurrentIndex(index)
            finally:
                self._syncing_participation = False
        self._refresh_participation_summary()

    def shutdown(self):
        self._closed.set()
        self.session_refresh.stop()
        self._cancel_read()
