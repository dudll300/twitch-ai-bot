"""Studio history browser. SQLite reads run in a cancellable daemon worker."""

from datetime import datetime
from queue import Empty, Queue
from threading import Event, Thread

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (QGridLayout, QHBoxLayout, QLineEdit, QListWidgetItem, QPushButton,
                              QSplitter, QVBoxLayout, QWidget, QApplication, QFrame, QMenu)

from message_history import MessageHistory, REFUND_STATUSES
from studio_rows import OrbitRowDelegate
from studio_icons import studio_icon
from studio_surfaces import GlowSurface
from ui_widgets import ReadingText, SessionRefresh, panel_badge, field
from ui_widgets import NoWheelComboBox, ScrollListWidget, ScrollPlainTextEdit, card, label, scroll_page, MasterDetail, Disclosure

STATUS_NAMES = {
    "queued": "В очереди · ответа ещё нет",
    "generating": "Запрос начат · результата нет", "generated": "Сгенерировано · отправка не подтверждена",
    "sent": "Отправлено", "preview": "Предпросмотр", "silent": "Решение: молчать",
    "skipped": "Не отправлено", "cancelled": "Отменено", "error": "Ошибка",
    "send_error": "Ошибка отправки · доставка не подтверждена",
    "delivery_unknown": "Нужна сверка · Twitch отклонил одно из сообщений",
    "rejected": "Отказ",
}
from safety import REASON_NAMES
REASONS = {**REASON_NAMES, "answer": "Ответ на вопрос", "reaction": "Реакция", "joke": "Шутка", "question": "Уточнение",
           "no_reason": "Нет повода для участия", "offtopic": "Вне темы канала",
           "streamer_request": REASON_NAMES["selector_streamer_request"],
           "already_answered": "На этот повод уже ответили", "insufficient_context": "Недостаточно контекста"}
EVENT_NAMES = {**STATUS_NAMES, "queued": "Принято в очередь", "generating": "Запрос начат", "generated": "Сгенерировано",
               "send_error": "Ошибка отправки", "context_invalidated": "Исключено из AI-контекста после модерации"}
DIAG_STAGES = {
    "question": "Вопрос", "answer": "Ответ", "ai_review": "AI-оценка", "context_review": "Проверка безопасности и смысла",
    "publication": "Публикация", "selector_request": "Запрос селектора", "selector_response": "Ответ селектора",
    "generator_request": "Запрос генератора", "generator_response": "Ответ генератора",
    "review_request": "Запрос проверки", "review_response": "Ответ проверки",
}
DIAG_STATUSES = {
    "allowed": "разрешено", "local_allowed": "локально разрешено", "blocked": "заблокировано",
    "error": "ошибка", "cancelled": "отменено",
}


def format_diagnostics(events):
    if not events:
        return "Нет диагностических данных для этой записи."
    blocks = []
    for item in events:
        stage = DIAG_STAGES.get(item.get("stage", ""), item.get("stage") or "Проверка")
        status = DIAG_STATUSES.get(item.get("status", ""), item.get("status") or "неизвестно")
        head = [f"{stage} · {status}"]
        if item.get("seconds") is not None:
            head.append(f"{item['seconds']:.2f} с")
        if item.get("ai_attempted") and item.get("model"):
            head.append("модель: " + str(item["model"]))
        lines = [" · ".join(head)]
        attempts = item.get("http_attempts")
        http_text = ("HTTP по стадиям: нет данных" if attempts is None else
                     f"HTTP: выбор {attempts[0]}, генерация {attempts[1]}, проверка {attempts[2]}")
        twitch = item.get("twitch_attempted")
        twitch_text = "Попытка Twitch: " + ("нет данных" if twitch is None else "да" if twitch else "нет")
        lines.append(f"{http_text} · {twitch_text}")
        meta = item.get("context_metadata") or {}
        if meta:
            timings = []
            for key, title in (("selector_ms", "селектор"), ("generator_ms", "генератор"),
                               ("review_ms", "проверка"), ("ttl_left_ms", "остаток TTL"),
                               ("http_timeout_ms", "таймаут HTTP")):
                if key in meta:
                    timings.append(f"{title} {meta[key]} мс")
            if timings:
                lines.append("Тайминги: " + ", ".join(timings))
            extras = []
            if meta.get("selector_model"):
                extras.append("модель селектора: " + str(meta["selector_model"]))
            if meta.get("ttl_limited"):
                extras.append("таймаут ограничен TTL")
            if "local_cards_enabled" in meta:
                extras.append(f"карточек включено: {meta['local_cards_enabled']}")
            if "local_direct" in meta:
                extras.append(f"совпало карточек: {meta['local_direct']}")
            if "creative_used" in meta:
                extras.append("творческая карточка: " + ("да" if meta["creative_used"] else "нет"))
            if "plan_components" in meta and meta["plan_components"] > 1:
                extras.append(f"несвязных групп в плане: {meta['plan_components']}")
            for key, title in (("new_messages", "новых сообщений"), ("candidates", "кандидатов"),
                               ("backoff", "серия молчаний"), ("ttl_skips", "пропусков по TTL"),
                               ("quota_skips", "пропусков по квоте")):
                if key in meta:
                    extras.append(f"{title}: {meta[key]}")
            if extras:
                lines.append("Контекст: " + ", ".join(extras))
        reasons = item.get("reasons") or ()
        if reasons:
            lines.append("Причины: " + ", ".join(REASONS.get(code, code) for code in reasons))
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks)


def timestamp(value, *, short=False):
    try:
        return datetime.fromtimestamp(value).strftime("%H:%M:%S" if short else "%d.%m.%Y %H:%M:%S")
    except (ValueError, TypeError, OverflowError, OSError):
        return "Время неизвестно"


def plain(text="", role="body", wrap=True):
    widget = label(text, role, wrap)
    widget.setTextFormat(Qt.PlainText)
    widget.setTextInteractionFlags(Qt.TextSelectableByMouse)
    return widget


def history_worker(store, tasks, output, closed):
    while not closed.is_set():
        task = tasks.get()
        if task is None:
            return
        kind, token, args, cancel = task
        if cancel.is_set():
            continue
        try:
            if kind == "page":
                query = dict(args)
                include_sessions = query.pop("include_sessions", False)
                result = store.page(**query, cancel=cancel)
                if include_sessions and not cancel.is_set():
                    result = {**result, "sessions": store.sessions(limit=50, cancel=cancel)}
            else:
                result = store.detail(**args, cancel=cancel)
            error = ""
        except Exception:
            result, error = None, "Не удалось прочитать историю. Проверьте папку с данными и свободное место."
        if not closed.is_set() and not cancel.is_set():
            output.put((kind, token, result, error))


from ui_widgets import StudioButton as QPushButton

class HistoryPage(GlowSurface):
    def __init__(self, root):
        super().__init__()
        self.store = MessageHistory(root)
        self._tasks, self._events = Queue(), Queue()
        self._closed = Event()
        self._tokens = {"page": 0, "detail": 0}
        self._pending = set()
        self._cancel = {"page": Event(), "detail": Event()}
        self._cursors = [None]
        self._rows = []
        self._more = False
        self._loading = False
        self._selected = None
        self._detail_id = None
        self._detail_row = None
        self._sessions = []
        self._sessions_loaded = False

        self._compact_layout = None
        outer = QVBoxLayout(self)
        outer.setContentsMargins(14, 14, 14, 14)
        outer.setSpacing(16)
        self._outer_layout = outer
        left, left_layout = card("Лента событий")
        left_layout.setContentsMargins(0, 0, 0, 0)
        left_layout.setSpacing(0)
        self.refresh_button = QPushButton("Обновить")
        self.refresh_button.setProperty("variant", "quiet")
        self.refresh_button.setFixedHeight(30)
        panel_badge(left_layout, self.refresh_button)
        filters = QWidget()
        filter_layout = QVBoxLayout(filters)
        filter_layout.setContentsMargins(18, 12, 18, 12)
        filter_layout.setSpacing(10)
        self._filter_layout = filter_layout
        search_row = QHBoxLayout()
        search_row.setSpacing(8)
        self.search = QLineEdit()
        self.search.setPlaceholderText("Вопрос, ответ или зритель")
        self.search.setAccessibleName("Поиск в истории сообщений")
        search_row.addWidget(self.search, 1)
        self.filters_toggle = QPushButton("Фильтры")
        self.filters_toggle.setProperty("variant", "quiet")
        self.filters_toggle.setCheckable(True)
        self.filters_toggle.setFixedHeight(34)
        self.filters_toggle.setAccessibleName("Показать дополнительные фильтры истории")
        self.filters_toggle.toggled.connect(self._sync_extra_filters)
        self.filters_toggle.hide()
        search_row.addWidget(self.filters_toggle)
        filter_layout.addLayout(search_row)
        self.status = NoWheelComboBox()
        for title, value in (("Все статусы", ""), ("Отправлено", "sent"), ("Предпросмотр", "preview"),
                             ("Не отправлено", "not_sent"), ("Молчание", "silent"), ("Ошибки", "errors"),
                             ("Отказы", "rejected"), ("Проверить возврат", "refund_check")):
            self.status.addItem(title, value)
        self.status.setAccessibleName("Результат ответа")
        self.status_chips = []
        chip_grid = QGridLayout()
        chip_grid.setContentsMargins(0, 0, 0, 0)
        chip_grid.setHorizontalSpacing(6)
        chip_grid.setVerticalSpacing(6)
        self._chip_grid = chip_grid
        chip_specs = (
            ("Все", ""), ("Отправлено", "sent"), ("Предпросмотр", "preview"),
            ("Молчание", "silent"), ("Ошибки", "errors"), ("Отклонено", "rejected"),
        )
        for idx, (title, value) in enumerate(chip_specs):
            button = QPushButton(title)
            button.setProperty("variant", "chip")
            button.setCheckable(True)
            button.clicked.connect(lambda checked=False, status=value: self.status.setCurrentIndex(self.status.findData(status)))
            chip_grid.addWidget(button, idx // 3, idx % 3)
            self.status_chips.append((button, value))
        def update_chips(*_):
            for button, value in self.status_chips:
                button.setChecked(value == self.status.currentData())
        self.status.currentIndexChanged.connect(update_chips)
        update_chips()
        filter_layout.addLayout(chip_grid)
        self.kind = NoWheelComboBox()
        for title, value in (("Все", ""), ("Награда канала", "reward"), ("Самостоятельное участие", "autonomous")):
            self.kind.addItem(title, value)
        self.kind.setAccessibleName("Тип записи в истории")
        self.session_filter = NoWheelComboBox()
        self.session_filter.addItem("Все запуски", "")
        self.session_filter.setAccessibleName("Фильтр по запуску бота")
        self.extra_filters = QWidget()
        extra_layout = QHBoxLayout(self.extra_filters)
        extra_layout.setContentsMargins(0, 0, 0, 0)
        extra_layout.setSpacing(10)
        extra_layout.addWidget(field("Источник", self.kind), 1)
        extra_layout.addWidget(field("Запуск", self.session_filter), 1)
        self._extra_filters_layout = extra_layout
        filter_layout.addWidget(self.extra_filters)
        self.status.setParent(filters)
        self.status.hide()
        status_menu = QMenu(self)
        self._status_actions = []
        for index in range(self.status.count()):
            action = status_menu.addAction(self.status.itemText(index))
            action.setCheckable(True)
            action.triggered.connect(lambda checked=False, value=index: self.status.setCurrentIndex(value))
            self._status_actions.append(action)
        def update_actions(*_):
            for index, action in enumerate(self._status_actions):
                action.setChecked(index == self.status.currentIndex())
        self.status.currentIndexChanged.connect(update_actions)
        update_actions()
        self.status_menu_button = QPushButton()
        self.status_menu_button.setIcon(studio_icon("sliders", size=16))
        self.status_menu_button.setProperty("variant", "quiet")
        self.status_menu_button.setAccessibleName("Все статусы истории")
        self.status_menu_button.setToolTip("Все статусы, включая «Проверить возврат»")
        self.status_menu_button.setFixedSize(30, 30)
        self.status_menu_button.clicked.connect(lambda: status_menu.popup(self.status_menu_button.mapToGlobal(self.status_menu_button.rect().bottomLeft())))
        left_layout.outer.itemAt(0).widget().layout().itemAt(0).layout().addWidget(self.status_menu_button)
        self.hint = plain("", "muted")
        self.hint.hide()
        filter_layout.addWidget(self.hint)
        self.reset_filters = QPushButton("Сбросить фильтры")
        self.reset_filters.clicked.connect(self._reset_filters)
        self.reset_filters.hide()
        filter_layout.addWidget(self.reset_filters)
        self.error = plain("", "error")
        self.error.hide()
        filter_layout.addWidget(self.error)
        left_layout.addWidget(filters)
        self.entries = ScrollListWidget()
        self.entries.setProperty("presentation", "rows")
        self.entries.setObjectName("historyEntries")
        self.entries.setItemDelegate(OrbitRowDelegate(self.entries))
        self.entries.setWordWrap(True)
        self.entries.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.entries.setAccessibleName("Сохранённые ответы и самостоятельные реплики")
        self.entries.setSpacing(0)
        left_layout.addWidget(self.entries, 1)
        pager = QHBoxLayout()
        pager.setContentsMargins(16, 10, 16, 12)
        pager.setSpacing(12)
        self._pager_layout = pager
        self.newer, self.older = QPushButton("Новее"), QPushButton("Старее")
        self.page_label = plain("", "muted")
        pager.addWidget(self.newer)
        pager.addWidget(self.page_label, 1)
        pager.addWidget(self.older)
        left_layout.addLayout(pager)
        detail_page = QWidget()
        detail_layout = QVBoxLayout(detail_page)
        detail_layout.setContentsMargins(0, 0, 0, 0)
        detail_layout.setSpacing(16)
        details, details_layout = card("Выбранное событие")
        self.badge = plain("Выберите запись", "historyStatus")
        self.badge.setWordWrap(False)
        panel_badge(details_layout, self.badge)
        self.meta = plain("", "muted")
        details_layout.addWidget(self.meta)
        self.question_label = plain("СООБЩЕНИЕ", "eyebrow")
        self.question = ReadingText("Полный запрос зрителя", maximum=240)
        details_layout.addWidget(self.question_label)
        details_layout.addWidget(self.question)
        rule = QFrame()
        rule.setObjectName("rule")
        rule.setFixedHeight(1)
        details_layout.addWidget(rule)
        self.answer_label = plain("ОТВЕТ", "eyebrow")
        self.answer = ReadingText("Сгенерированный или отправленный ответ", emphasis=True, maximum=420)
        details_layout.addWidget(self.answer_label)
        details_layout.addWidget(self.answer)
        self.reason = plain("", "muted")
        details_layout.addWidget(self.reason)
        self.notice_label = plain("Уведомление, переданное Twitch", "caption")
        self.notice = ReadingText("Отправленное служебное уведомление")
        details_layout.addWidget(self.notice_label)
        details_layout.addWidget(self.notice)
        self.timeline = plain("", "muted")
        self.timeline_disclosure = Disclosure("Ход обработки", self.timeline)
        details_layout.addWidget(self.timeline_disclosure)
        self.diagnostics = plain("", "muted")
        self.diagnostics_disclosure = Disclosure("Диагностика обработки", self.diagnostics)
        details_layout.addWidget(self.diagnostics_disclosure)
        copy_row = QHBoxLayout()
        self.copy_buttons = []
        for title, editor in (("Копировать вопрос", self.question), ("Копировать ответ", self.answer)):
            button = QPushButton(title)
            button.clicked.connect(lambda checked=False, source=editor: QApplication.clipboard().setText(source.toPlainText()))
            copy_row.addWidget(button)
            self.copy_buttons.append(button)
        details_layout.addLayout(copy_row)
        detail_layout.addWidget(details)
        context_card, context_layout = card("Контекст события")
        self.context = self._editor("Разговор, по которому сформирована реплика", 280)
        self.context_disclosure = Disclosure("Показать контекст", self.context)
        self.context_button = self.context_disclosure.button
        self.context_button.toggled.connect(self._toggle_context)
        context_layout.addWidget(self.context_disclosure)
        self.instructions = self._editor("Инструкции, использованные при генерации", 260)
        self.instructions_disclosure = Disclosure("Показать инструкции запроса", self.instructions)
        self.instructions_button = self.instructions_disclosure.button
        self.instructions_button.toggled.connect(self._toggle_instructions)
        context_layout.addWidget(self.instructions_disclosure)
        self.context_card = context_card
        detail_layout.addWidget(context_card)
        detail_layout.addStretch()
        right = scroll_page(detail_page, ambient=False)
        self.master_detail = MasterDetail(left, right)
        right.setMinimumWidth(420)
        self.master_detail.restore_sizes([520, 520])
        outer.addWidget(self.master_detail, 1)


        self.refresh_button.clicked.connect(lambda: self.refresh(reset=True))
        self.newer.clicked.connect(self._newer)
        self.older.clicked.connect(self._older)
        self.entries.currentItemChanged.connect(self._selection)
        self.entries.itemClicked.connect(lambda *_: self.master_detail.show_detail())
        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(200)
        self._search_timer.timeout.connect(lambda: self.refresh(reset=True))
        self.search.textChanged.connect(self._search_changed)
        self.kind.currentIndexChanged.connect(self._extra_filter_changed)
        self.session_filter.currentIndexChanged.connect(self._extra_filter_changed)
        self.status.currentIndexChanged.connect(lambda: self.refresh(reset=True))
        self._poll = QTimer(self)
        self._poll.setInterval(100)
        self._poll.timeout.connect(self._drain)
        self.session_refresh = SessionRefresh(self, 2000, self._live_refresh)
        self._clear_detail()
        self.newer.setEnabled(False)
        self.older.setEnabled(False)
        Thread(target=history_worker, args=(self.store, self._tasks, self._events, self._closed),
               daemon=True, name="history-reader").start()

    @staticmethod
    def _editor(name, height):
        editor = ScrollPlainTextEdit()
        editor.setReadOnly(True)
        editor.setAccessibleName(name)
        editor.setMinimumHeight(height)
        editor.setMaximumHeight(height + 60)
        return editor

    def _request(self, category, **args):
        if self._closed.is_set() or not self.isVisible():
            return
        self._cancel[category].set()
        self._cancel[category] = Event()
        self._tokens[category] += 1
        self._tasks.put((category, self._tokens[category], args, self._cancel[category]))
        self._pending.add(category)
        self._sync_poll()

    def _cancel_request(self, category):
        self._cancel[category].set()
        self._tokens[category] += 1
        self._pending.discard(category)
        self._sync_poll()

    def _sync_poll(self):
        interval = 16 if "detail" in self._pending else 100
        if not self._pending:
            self._poll.stop()
        if self._poll.interval() != interval:
            self._poll.setInterval(interval)
        if self._pending and not self._poll.isActive():
            self._poll.start()

    def _search_changed(self):
        self._cursors = [None]
        if self.isVisible() and not self._closed.is_set():
            self._search_timer.start()

    def refresh(self, *, reset=False):
        if self._closed.is_set():
            return
        if reset:
            self._cursors = [None]
        if not self.isVisible():
            return
        self._search_timer.stop()
        self._loading = True
        self.hint.setText("Загружаю историю…")
        self.newer.setEnabled(False)
        self.older.setEnabled(False)
        self._request("page", kind=self.kind.currentData(), status=self.status.currentData(),
                      session=self.session_filter.currentData() or "",
                      search=self.search.text(), before=self._cursors[-1],
                      include_sessions=reset or not self._sessions_loaded)

    def _extra_filter_count(self):
        return int(bool(self.kind.currentData())) + int(bool(self.session_filter.currentData()))

    def _extra_filter_changed(self):
        self._update_filters_toggle()
        self.refresh(reset=True)

    def _update_filters_toggle(self):
        active = self._extra_filter_count()
        self.filters_toggle.setText(f"Фильтры · {active}" if active else "Фильтры")

    def _sync_extra_filters(self, *_):
        compact = bool(self._compact_layout)
        self.filters_toggle.setVisible(compact)
        self.extra_filters.setVisible((not compact) or self.filters_toggle.isChecked())
        self._update_filters_toggle()

    def _sync_compact_layout(self):
        compact = 0 < self.height() < 480
        if compact == self._compact_layout:
            return
        self._compact_layout = compact
        self._outer_layout.setContentsMargins(*(8, 8, 8, 8) if compact else (14, 14, 14, 14))
        self._filter_layout.setContentsMargins(*(14, 5, 14, 5) if compact else (18, 12, 18, 12))
        self._filter_layout.setSpacing(5 if compact else 10)
        self._chip_grid.setVerticalSpacing(4 if compact else 6)
        for button, _ in self.status_chips:
            button.setFixedHeight(28 if compact else 32)
        self._pager_layout.setContentsMargins(*(12, 5, 12, 5) if compact else (16, 10, 16, 12))
        for button in (self.newer, self.older):
            button.setFixedHeight(28 if compact else 36)
        self._sync_extra_filters()

    def _update_sessions(self, rows):
        self._sessions_loaded = True
        if rows == self._sessions:
            return
        self._sessions = list(rows)
        current = self.session_filter.currentData() or ""
        blocked = self.session_filter.blockSignals(True)
        try:
            self.session_filter.clear()
            self.session_filter.addItem("Все запуски", "")
            for entry in rows:
                stamp = timestamp(entry.get("started"))[:16]
                short_stamp = stamp[:5] + stamp[10:16] if len(stamp) >= 16 else stamp
                ver = f" · v{entry['version']}" if entry.get("version") else ""
                count = entry.get("count", 0)
                label_text = f"{short_stamp}{ver} ({count})"
                self.session_filter.addItem(label_text, entry["session"])
                tip = f"{stamp}{ver} · записей: {count} · id {entry['session'][:8]}"
                if entry.get("commit_id"):
                    tip += f" · {entry['commit_id'][:7]}"
                self.session_filter.setItemData(self.session_filter.count() - 1, tip, Qt.ToolTipRole)
            index = self.session_filter.findData(current)
            self.session_filter.setCurrentIndex(index if index >= 0 else 0)
        finally:
            self.session_filter.blockSignals(blocked)
        self._update_filters_toggle()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._sync_compact_layout()

    def showEvent(self, event):
        super().showEvent(event)
        self._sync_compact_layout()
        if not self._closed.is_set():
            self.session_refresh.shown()

    def hideEvent(self, event):
        self.session_refresh.stop()
        self._search_timer.stop()
        self._loading = False
        for category in self._tokens:
            self._cancel_request(category)
        super().hideEvent(event)

    def _live_refresh(self):
        if not self._pending and not self._search_timer.isActive() and len(self._cursors) == 1:
            self.refresh()

    def _newer(self):
        if len(self._cursors) > 1:
            self._cursors.pop()
            self.refresh()

    def _older(self):
        if self._more and self._rows:
            self._cursors.append(self._rows[-1]["seq"])
            self.refresh()

    def _drain(self):
        while not self._closed.is_set():
            try:
                kind, token, result, error = self._events.get_nowait()
            except Empty:
                break
            if token != self._tokens[kind]:
                continue
            self._pending.discard(kind)
            self.error.setText(error)
            self.error.setVisible(bool(error))
            if kind == "page":
                self._loading = False
                if error:
                    self.hint.setText("История недоступна. Сохранённые файлы не изменены.")
                    continue
                if "sessions" in result:
                    self._update_sessions(result["sessions"])
                rows_changed = self._rows != result["rows"]
                self._rows, self._more = result["rows"], result["more"]
                if rows_changed:
                    selected = self._selected
                    self.entries.blockSignals(True)
                    self.entries.itemDelegate().selection.reset()
                    old_scroll = self.entries.verticalScrollBar().value()
                    self.entries.clear()
                    select_index = 0
                    for index, row in enumerate(self._rows):
                        source = "Награда" if row["kind"] == "reward" else "Самостоятельная реплика"
                        target = " · @" + row["viewer"] if row["viewer"] else ""
                        body = row["answer"] or row["sent_text"] or row["question"] or REASONS.get(row["reason"], row["reason"])
                        body = " ".join(body.split())
                        item = QListWidgetItem(f"{timestamp(row['created'])} · {source}{target}\n"
                                               f"{STATUS_NAMES.get(row['status'], row['status'])}\n{body[:140]}")
                        item.setData(Qt.UserRole, row["id"])
                        item.setData(Qt.UserRole + 1, dict(time=timestamp(row["created"], short=True)[:5],
                            title=" ".join((row["question"] or row["answer"] or row["sent_text"] or REASONS.get(row["reason"], row["reason"]) or STATUS_NAMES.get(row["status"], row["status"])).split()),
                            subtitle=" · ".join(part for part in (row["viewer"], source, STATUS_NAMES.get(row["status"], row["status"])) if part),
                            date=timestamp(row["created"]).split(" ")[0]))
                        self.entries.addItem(item)
                        if row["id"] == selected:
                            select_index = index
                    self.entries.blockSignals(False)
                self.newer.setEnabled(len(self._cursors) > 1)
                self.older.setEnabled(self._more)
                self.page_label.setText(f"Страница {len(self._cursors)}")
                has_filters = bool(self.kind.currentData() or self.status.currentData()
                                   or self.session_filter.currentData() or self.search.text().strip())
                self.hint.setText(f"Записей на странице: {len(self._rows)}. Самые новые — сверху." if self._rows else
                                  "Ничего не найдено. Сбросьте фильтры или измените поиск." if has_filters else "История пуста. Запустите бота — здесь появятся ответы и решения.")
                self.reset_filters.setVisible(not self._rows and has_filters)
                self.hint.setVisible(not self._rows)
                if self._rows:
                    if rows_changed:
                        self.entries.setCurrentRow(select_index)
                        self.entries.verticalScrollBar().setValue(old_scroll)
                    else:
                        # A background refresh must not reset the travelling
                        # selection when the visible rows have not changed.
                        self._selection(self.entries.currentItem())
                else:
                    self._selected = None
                    self._cancel_request("detail")
                    self._clear_detail()
            else:
                if error or result is None:
                    self._clear_detail()
                    self.badge.setText("Запись недоступна" if not error else "Не удалось загрузить")
                elif result["id"] == self._selected:
                    self._render(result)
        self._sync_poll()

    def _reset_filters(self):
        for combo in (self.kind, self.session_filter, self.status):
            blocked = combo.blockSignals(True)
            combo.setCurrentIndex(0)
            combo.blockSignals(blocked)
        for button, value in self.status_chips:
            button.setChecked(value == "")
        for index, action in enumerate(self._status_actions):
            action.setChecked(index == 0)
        self._update_filters_toggle()
        blocked = self.search.blockSignals(True)
        self.search.clear()
        self.search.blockSignals(blocked)
        self.refresh(reset=True)

    def _selection(self, item, previous=None):
        if item is None:
            return
        record_id = item.data(Qt.UserRole)
        if record_id != self._detail_id:
            self.badge.setText("Загрузка…")
            for button in self.copy_buttons:
                button.setEnabled(False)
        self._selected = record_id
        self._request("detail", record_id=record_id)

    def _clear_detail(self):
        self._detail_row = None
        for button in self.copy_buttons:
            button.setEnabled(False)
        self._detail_id = None
        self.badge.setText("Выберите запись")
        self.meta.clear()
        self.reason.clear()
        self.question.clear()
        self.answer.clear()
        self.timeline.clear()
        self.diagnostics.clear()
        self.notice.clear()
        for widget in (self.question, self.question_label, self.notice, self.notice_label, self.context_card):
            widget.hide()

    def _render(self, row):
        if self._detail_row == row and self.copy_buttons[0].isEnabled():
            return
        self._detail_row = row
        self._detail_id = row["id"]
        for button in self.copy_buttons:
            button.setEnabled(True)
        self.badge.setText(STATUS_NAMES.get(row["status"], row["status"]))
        self.badge.setProperty("state", row["status"])
        self.badge.style().unpolish(self.badge)
        self.badge.style().polish(self.badge)
        source = "Ответ на награду" if row["kind"] == "reward" else "Самостоятельная реплика"
        metadata = " · ".join(part for part in (timestamp(row["created"]), source,
            "#" + row["channel"] if row["channel"] else "", "@" + row["viewer"] if row["viewer"] else "",
            row["model"]) if part)
        if row["kind"] == "reward":
            if row.get("redemption_id"):
                metadata += "\nНаграда: " + row["redemption_id"]
            if row["status"] in REFUND_STATUSES:
                if row["status"] == "delivery_unknown":
                    metadata += "\nНеизвестно, к какой реплике относится отказ Twitch. Сверьте чат до возврата баллов."
                elif row.get("redemption_delivered"):
                    metadata += "\nПовторная попытка по этой награде была доставлена."
                else:
                    if row["status"] == "send_error":
                        metadata += "\nДоставка в Twitch не подтверждена. Автоматический повтор не выполняется."
                    metadata += "\nПроверьте в Twitch, нужен ли возврат баллов за эту награду."
        self.meta.setText(metadata)
        self.reason.setText(REASONS.get(row["reason"], row["reason"]))
        has_question = bool(row["question"])
        self.question_label.setVisible(has_question)
        self.question.setVisible(has_question)
        self.question.setPlainText(row["question"])
        self.answer_label.setText("Решение" if row["action"] == "silent" else "Ответ")
        self.answer.setPlainText("Бот решил промолчать." if row["action"] == "silent" else
            (row["sent_text"] if row["status"] == "sent" else row["answer"] or row["sent_text"]) or "Ответ не получен.")
        show_notice = bool(row["sent_text"] and row["answer"] and row["status"] != "sent")
        self.notice_label.setVisible(show_notice)
        self.notice.setVisible(show_notice)
        self.notice.setPlainText(row["sent_text"])
        self.timeline.setText(" → ".join(f"{timestamp(event['time'], short=True)} {EVENT_NAMES.get(event['status'], event['status'])}"
                                         for event in row["events"]))
        self.diagnostics.setText(format_diagnostics(row.get("safety_events")))
        context = row["context"]
        self.context_card.setVisible(bool(context) and row["action"] != "silent")
        if context:
            lines = []
            if context.get("intent"):
                lines.append("Цель реплики: " + context["intent"] + "\n")
            basis = set(context.get("basis", ()))
            for message in context.get("conversation", ()):
                mark = " · повод" if message.get("sequence") in basis else ""
                lines.append(f"{timestamp(message.get('time'), short=True)} @{message.get('author', '')}{mark}\n{message.get('text', '')}\n")
            if context.get("recent_bot_replies"):
                lines.append("Предыдущие ответы бота, учтённые в запросе:\n")
                lines.extend(str(message.get("text", "")) + "\n" for message in context["recent_bot_replies"])
            self.context.setPlainText("\n".join(lines))
            instructions = "\n\n".join(message["content"] for message in context.get("request_messages", ())
                                        if message.get("role") == "system")
            self.instructions.setPlainText(instructions)
            self.instructions_disclosure.setVisible(bool(instructions))
        else:
            self.context.clear()
            self.instructions.clear()
        self._toggle_context(self.context_button.isChecked())
        self._toggle_instructions(self.instructions_button.isChecked())

    def _toggle_context(self, checked):
        self.context_disclosure.title = "Скрыть контекст" if checked else "Показать контекст"
        self.context_button.setText(self.context_disclosure.title)
        self.context_button.setAccessibleName(self.context_disclosure.title)

    def _toggle_instructions(self, checked):
        self.instructions_disclosure.title = "Скрыть инструкции запроса" if checked else "Показать инструкции запроса"
        self.instructions_button.setText(self.instructions_disclosure.title)
        self.instructions_button.setAccessibleName(self.instructions_disclosure.title)

    def shutdown(self):
        self._closed.set()
        for cancel in self._cancel.values():
            cancel.set()
        self._poll.stop()
        self.session_refresh.stop()
        self._search_timer.stop()
        self._tasks.put(None)
