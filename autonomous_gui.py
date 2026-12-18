"""Live participation controls and a human-readable decision journal."""

from dataclasses import asdict
from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (QAbstractSpinBox, QFrame, QGridLayout, QHBoxLayout, QLineEdit,
                               QListWidgetItem, QPushButton, QVBoxLayout, QWidget)

from autonomous import AutoSettings, MINIMUM_VALUES, load_settings, save_settings, validate_settings
from safety import REASON_NAMES
from participation import PARTICIPATION
from studio_rows import OrbitRowDelegate
from ui_widgets import (NoWheelComboBox, ScrollListWidget, ScrollPlainTextEdit, ToggleSwitch,
                        card, field, label, scroll_page, Disclosure)


PARAMETERS = (
    ("pause_seconds", "Пауза между репликами", " с"),
    ("hourly_limit", "Максимум реплик за час", ""),
    ("request_hourly_limit", "AI-запросов за час", ""),
    ("context_count", "Сообщений в контексте", ""),
    ("freshness_seconds", "Срок свежести контекста", " с"),
    ("check_min_seconds", "Пауза между AI-проверками · от", " с"),
    ("check_max_seconds", "Пауза между AI-проверками · до", " с"),
    ("active_seconds", "Последнее сообщение не старше", " с"),
    ("min_messages", "Минимум сообщений для проверки", ""),
    ("min_authors", "Минимум разных авторов", ""),
    ("max_chars", "Максимальная длина реплики", " симв."),
    ("settle_seconds", "Ожидание паузы в разговоре", " с"),
    ("max_wait_seconds", "Максимальное ожидание фрагмента", " с"),
    ("reply_ttl_seconds", "Срок актуальности ответа", " с"),
)
PRIMARY_KEYS = ("pause_seconds", "hourly_limit", "request_hourly_limit")
MAX_JOURNAL_ITEMS = 200


from ui_widgets import StudioButton as QPushButton

from studio_controls import NumberInput
from ui_widgets import ResponsiveColumns


class AutonomousPage(QWidget):
    changed = Signal()
    def __init__(self, root):
        super().__init__()
        self.path = root / "autonomous.json"
        self._loading = True
        self._running = False
        try:
            self.saved, self.revision = load_settings(self.path)
            error = ""
        except (OSError, ValueError, TypeError):
            self.saved = AutoSettings()
            self.revision = "invalid"
            error = "Файл настроек повреждён. Режим выключен; проверьте параметры и сохраните их заново."
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        content = QWidget()
        layout = QVBoxLayout(content)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(20)
        main, main_layout = card("Участие в чате")
        controls = QHBoxLayout()
        self.enabled = ToggleSwitch("Включить режим")
        self.enabled.setAccessibleName("Самостоятельные реплики включены")
        self.enabled.setChecked(self.saved.enabled)
        controls.addWidget(self.enabled)
        controls.addStretch()
        self.mode = NoWheelComboBox()
        self.mode.addItem("Предпросмотр", "preview")
        self.mode.addItem("Публикация", "publish")
        self.mode.setSizeAdjustPolicy(NoWheelComboBox.AdjustToContents)
        self.mode.setMinimumContentsLength(0)
        self.mode.setCurrentIndex(0 if self.saved.mode == "preview" else 1)
        self.mode.setAccessibleName("Режим отправки самостоятельных реплик")
        controls.addWidget(self.mode)
        main_layout.addLayout(controls)
        self.participation = NoWheelComboBox()
        for value, (caption, _) in PARTICIPATION.items():
            self.participation.addItem(caption, value)
        self.participation.setCurrentIndex(self.participation.findData(self.saved.participation))
        main_layout.setSpacing(10)
        main_layout.addWidget(field("Характер участия", self.participation))
        self.state = label("", "caption", True)
        main_layout.addWidget(self.state)
        info_panel = QWidget()
        info_layout = QVBoxLayout(info_panel)
        info_layout.setContentsMargins(0, 0, 0, 0)
        info_layout.setSpacing(8)
        info_layout.addWidget(label(
            "Осторожный — явные поводы; собеседник — поддержка разговора; активный — больше инициативы. "
            "Награды всегда в приоритете.",
            "muted", True))
        info_layout.addWidget(label(
            "Предпросмотр показывает решения только здесь. Публикация отправляет реплики в Twitch. "
            "При выключении чат не собирается, контекст очищается, подготовленные реплики отменяются.",
            "muted", True))
        info_layout.addWidget(label(
            "Предпросмотр учитывает те же паузы и лимиты. Выбор разговора — один запрос, написание ответа — ещё один. "
            "Оба входят в лимит AI-запросов и срок актуальности; молчание тоже может расходовать баланс.",
            "muted", True))
        self.info_disclosure = Disclosure("Как работает участие и расход API", info_panel)
        main_layout.addWidget(self.info_disclosure)
        layout.addWidget(main)
        self.error = label(error, "error", True)
        self.error.setVisible(bool(error))
        layout.addWidget(self.error)
        instructions, instructions_layout = card("Инструкции самостоятельного участия",
            "Общий промпт задаёт характер и манеру общения. Эти инструкции объясняют, как поддержать один выбранный разговор: ответить, отреагировать, уточнить или пошутить.")
        self.autonomous_prompt = ScrollPlainTextEdit(self.saved.autonomous_prompt)
        self.autonomous_prompt.setMinimumHeight(260)
        self.autonomous_prompt.setAccessibleName("Инструкции самостоятельного участия")
        self.autonomous_prompt.setPlaceholderText("Опишите, какие реплики уместны для вашего канала. Сохраняйте привязку к одному разговору и не требуйте шутку в каждом ответе.")
        self.autonomous_prompt.textChanged.connect(self._edited)
        instructions_layout.addWidget(self.autonomous_prompt)
        self.reset_prompt_button = QPushButton("Вернуть стандартные инструкции")
        self.reset_prompt_button.setProperty("variant", "quiet")
        self.reset_prompt_button.clicked.connect(self.reset_prompt)
        prompt_footer = QWidget()
        footer_layout = QVBoxLayout(prompt_footer)
        footer_layout.setContentsMargins(0, 0, 0, 0)
        footer_layout.setSpacing(16)
        self.prompt_rule = QFrame()
        self.prompt_rule.setObjectName("rule")
        self.prompt_rule.setFixedHeight(1)
        footer_layout.addWidget(self.prompt_rule)
        footer_layout.addWidget(self.reset_prompt_button, 0, Qt.AlignLeft)
        instructions_layout.addWidget(prompt_footer)
        instructions_layout.addWidget(label(
            "Изменения текста и числовых параметров применяются вместе по кнопке «Сохранить и применить». "
            "До 10 000 символов; пустое поле оставляет обязательные правила приложения. "
            "Сначала AI выбирает одну цепочку и повод, затем пишет реплику только по ней. "
            "Шутка необязательна; качество и уместность оценивайте в предпросмотре.",
            "muted", True))

        options, options_layout = card("Частота и модель селектора")
        grid = QGridLayout()
        grid.setHorizontalSpacing(18)
        grid.setVerticalSpacing(12)
        grid.setColumnStretch(0, 1)
        grid.setColumnStretch(1, 1)
        self.inputs = {}
        self.advanced_panel = QWidget()
        advanced_grid = QGridLayout(self.advanced_panel)
        advanced_grid.setContentsMargins(0, 0, 0, 0)
        advanced_grid.setHorizontalSpacing(18)
        advanced_grid.setVerticalSpacing(14)
        advanced_grid.setColumnStretch(0, 1)
        advanced_grid.setColumnStretch(1, 1)
        primary_index = 0
        advanced_index = 0
        for key, title, suffix in PARAMETERS:
            spin = NumberInput()
            spin.setButtonSymbols(QAbstractSpinBox.PlusMinus)
            spin.setRange(MINIMUM_VALUES[key], 2147483647)  # QSpinBox's native integer capacity.
            spin.setValue(getattr(self.saved, key))
            spin.setSuffix(suffix)
            spin.setKeyboardTracking(False)
            self.inputs[key] = spin
            if key in PRIMARY_KEYS:
                grid.addWidget(field(title, spin), primary_index // 2, primary_index % 2)
                primary_index += 1
            else:
                advanced_grid.addWidget(field(title, spin), advanced_index // 2, advanced_index % 2)
                advanced_index += 1
            spin.valueChanged.connect(self._edited)
        self.selector_model = QLineEdit(self.saved.selector_model)
        self.selector_model.setPlaceholderText("Как основная модель")
        self.selector_model.setAccessibleName("Модель выбора ситуации (селектор)")
        self.selector_model.setToolTip(
            "Необязательно. Более лёгкая модель только для 1-го этапа (выбор ветки или молчание); "
            "саму реплику всегда пишет основная модель.")
        self.selector_model.textChanged.connect(self._edited)
        grid.addWidget(field("Модель селектора", self.selector_model), 1, 1)
        self.allow_unaddressed = ToggleSwitch("Разрешать реплики в общий чат без @ника")
        self.allow_unaddressed.setAccessibleName("Разрешать реплики в общий чат без @ника")
        self.allow_unaddressed.setChecked(self.saved.allow_unaddressed)
        self.allow_unaddressed.toggled.connect(self._edited)
        grid.addWidget(self.allow_unaddressed, 2, 0, 1, 2)
        options_layout.addLayout(grid)
        self.advanced_disclosure = Disclosure("Расширенные настройки", self.advanced_panel)
        self.advanced_button = self.advanced_disclosure.button
        self.advanced_button.setAccessibleName("Показать расширенные настройки")
        self.advanced_button.toggled.connect(self._toggle_advanced)
        options_layout.addWidget(self.advanced_disclosure)
        actions = QHBoxLayout()
        self.hint = label("Инструкции и параметры сохранены", "muted", True)
        actions.addWidget(self.hint, 1)
        self.reset_button = QPushButton("Сбросить настройки")
        self.reset_button.clicked.connect(self.reset)
        actions.addWidget(self.reset_button)
        self.apply_button = QPushButton("Применить")
        self.apply_button.clicked.connect(self.apply)
        actions.addWidget(self.apply_button)
        options_layout.addLayout(actions)
        layout.addWidget(options)
        journal, journal_layout = card("Решения и реплики", "Текущий запуск. Сообщения зрителей не записываются.")
        journal_layout.setContentsMargins(0, 0, 0, 0)
        journal_layout.setSpacing(0)
        self.empty_journal = QWidget()
        empty_box = QVBoxLayout(self.empty_journal)
        empty_box.setContentsMargins(24, 28, 24, 28)
        empty_box.addWidget(label(
            "После запуска бота здесь появятся решения: промолчать, ответить, отреагировать, пошутить или задать вопрос.",
            "muted", True))
        journal_layout.addWidget(self.empty_journal)
        self.entries_list = ScrollListWidget()
        self.entries_list.setProperty("presentation", "rows")
        self.entries_list.setItemDelegate(OrbitRowDelegate(self.entries_list, "record"))
        self.entries_list.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.entries_list.setSelectionMode(ScrollListWidget.NoSelection)
        self.entries_list.setMinimumHeight(260)
        self.entries_list.setMaximumHeight(420)
        self.entries_list.setAccessibleName("Лента решений самостоятельных реплик")
        self.entries_list.hide()
        journal_layout.addWidget(self.entries_list, 1)
        self.log = ScrollPlainTextEdit(self)
        self.log.setReadOnly(True)
        self.log.document().setMaximumBlockCount(1000)
        self.log.setAccessibleName("Журнал самостоятельных реплик")
        self.log.hide()
        layout.removeWidget(main)
        layout.removeWidget(options)
        left, right = QWidget(), QWidget()
        left_box, right_box = QVBoxLayout(left), QVBoxLayout(right)
        for box in (left_box, right_box):
            box.setContentsMargins(0, 0, 0, 0)
            box.setSpacing(16)
        left_box.addWidget(main)
        left_box.addWidget(options)
        left_box.addStretch()
        right_box.addWidget(journal)
        self.instructions_disclosure = Disclosure("Инструкции самостоятельного участия", instructions)
        right_box.addWidget(self.instructions_disclosure)
        right_box.addStretch()
        layout.addWidget(ResponsiveColumns(left, right, threshold=850))
        outer.addWidget(scroll_page(content))
        self.enabled.toggled.connect(self._live_change)
        self.mode.currentIndexChanged.connect(self._live_change)
        self.participation.currentIndexChanged.connect(self._live_change)
        self._loading = False
        self.set_running(False)

    def _edited(self, *_):
        if not self._loading:
            self._update_hint()

    def _update_hint(self):
        changed = self.dirty
        self.hint.setText("Текст или параметры изменены — нажмите «Сохранить и применить»" if changed else
                          "Инструкции и параметры сохранены")
        self.changed.emit()

    @property
    def dirty(self):
        return (self.autonomous_prompt.toPlainText() != self.saved.autonomous_prompt
                or self.allow_unaddressed.isChecked() != self.saved.allow_unaddressed
                or self.selector_model.text().strip() != self.saved.selector_model
                or any(widget.value() != getattr(self.saved, key) for key, widget in self.inputs.items()))

    def revert(self):
        self._loading = True
        try:
            for key, widget in self.inputs.items():
                widget.setValue(getattr(self.saved, key))
            self.allow_unaddressed.setChecked(self.saved.allow_unaddressed)
            self.selector_model.setText(self.saved.selector_model)
            self.autonomous_prompt.setPlainText(self.saved.autonomous_prompt)
        finally:
            self._loading = False
        self._update_hint()

    def reset_prompt(self):
        # Restoring instructions is an editor action; it does not enable the mode
        # or save unrelated numeric drafts.
        self.autonomous_prompt.setPlainText(AutoSettings().autonomous_prompt)

    def _toggle_advanced(self, expanded):
        self.advanced_button.setText("Скрыть расширенные настройки" if expanded else "Расширенные настройки")
        self.advanced_disclosure.title = self.advanced_button.text()
        self.advanced_button.setAccessibleName("Скрыть расширенные настройки" if expanded else
                                               "Показать расширенные настройки")

    def _live_change(self, *_):
        if self._loading:
            return
        # Live controls use saved instructions and numbers, leaving all drafts intact.
        values = asdict(self.saved)
        values.update(enabled=self.enabled.isChecked(), mode=self.mode.currentData(), participation=self.participation.currentData())
        self._save(validate_settings(values))

    def set_live_mode(self, choice):
        if self._loading or choice not in ("off", "preview", "publish"):
            return False
        values = asdict(self.saved)
        if choice == "off":
            values["enabled"] = False
        else:
            values["enabled"] = True
            values["mode"] = choice
        ok = self._save(validate_settings(values))
        if ok:
            self._loading = True
            try:
                self.enabled.setChecked(self.saved.enabled)
                self.mode.setCurrentIndex(0 if self.saved.mode == "preview" else 1)
            finally:
                self._loading = False
        return ok

    def _save(self, settings):
        try:
            save_settings(self.path, settings)
        except (OSError, ValueError) as exc:
            self.error.setText(f"Не удалось применить настройки: {exc}")
            self.error.show()
            self._loading = True
            self.enabled.setChecked(self.saved.enabled)
            self.mode.setCurrentIndex(0 if self.saved.mode == "preview" else 1)
            self.participation.setCurrentIndex(self.participation.findData(self.saved.participation))
            self._loading = False
            return False
        self.saved = settings
        self.revision = load_settings(self.path)[1]
        self.error.hide()
        self.set_running(self._running)
        self._update_hint()
        return True

    def draft(self):
        values = {key: widget.value() for key, widget in self.inputs.items()}
        values.update(enabled=self.enabled.isChecked(), mode=self.mode.currentData(), participation=self.participation.currentData(),
                      autonomous_prompt=self.autonomous_prompt.toPlainText(),
                      allow_unaddressed=self.allow_unaddressed.isChecked(),
                      selector_model=self.selector_model.text())
        return values

    def apply(self):
        try:
            settings = validate_settings(self.draft())
        except ValueError as exc:
            self.advanced_button.setChecked(True)
            self.error.setText(str(exc))
            self.error.show()
            return False
        return self._save(settings)

    def reset(self):
        defaults = AutoSettings()
        if not self._save(defaults):
            return False
        self._loading = True
        try:
            self.enabled.setChecked(defaults.enabled)
            self.mode.setCurrentIndex(self.mode.findData(defaults.mode))
            self.participation.setCurrentIndex(self.participation.findData(defaults.participation))
            for key, widget in self.inputs.items():
                widget.setValue(getattr(defaults, key))
            self.allow_unaddressed.setChecked(defaults.allow_unaddressed)
            self.selector_model.setText(defaults.selector_model)
            self.autonomous_prompt.setPlainText(defaults.autonomous_prompt)
        finally:
            self._loading = False
        self.hint.setText("Настройки по умолчанию сохранены. Режим выключен.")
        return True

    def set_running(self, running):
        self._running = running
        self.state.setText("Включение, режим и характер участия действуют сразу." if running else
                           "Инструкции и частота сохраняются отдельно. Режим сейчас выключен." if not self.saved.enabled else "Режим сохранён для следующего запуска.")

    def clear_events(self):
        self.log.clear()
        self.entries_list.clear()
        self.entries_list.hide()
        self.empty_journal.show()

    def push_event(self, event):
        statuses = {"settings": "Настройки", "pending": "Проверка AI", "silent": "Промолчать",
                    "preview": "Предпросмотр", "published": "Отправлено в чат",
                    "skipped": "Пропущено", "error": "Ошибка"}
        actions = {"answer": "ответ", "reaction": "реакция", "joke": "шутка", "question": "вопрос", "silent": "молчание"}
        status = statuses.get(event.get("status"), "Событие")
        action = actions.get(event.get("action"), "")
        reasons = {**REASON_NAMES,
                   "no_reason": "Нет уместного повода.", "offtopic": "Постороннее задание или тема.",
                   "streamer_request": REASON_NAMES["selector_streamer_request"] + ".",
                   "already_answered": "Вопрос уже закрыт.", "insufficient_context": "Недостаточно контекста."}
        reason = event.get("reason", "")
        body = event.get("text") or reasons.get(reason, reason) or "Без реплики."
        raw_time = event.get("time", "")
        heading = f"[{raw_time}] {status}" + (f" · {action}" if action else "")
        if event.get("target"):
            heading += " · @" + event["target"]
        if event.get("basis"):
            heading += " · сообщения " + ", ".join(str(value) for value in event["basis"])
        self.log.appendPlainText(heading + "\n" + str(body) + "\n")
        bar = self.entries_list.verticalScrollBar()
        stick_bottom = self.entries_list.count() == 0 or bar.value() >= bar.maximum() - 12
        clean_body = " ".join(str(body).split())
        subtitle_parts = [status]
        if action:
            subtitle_parts.append(action)
        if event.get("target"):
            subtitle_parts.append("@" + event["target"])
        detail_line = ""
        if event.get("basis"):
            detail_line = "сообщения " + ", ".join(str(value) for value in event["basis"])
        item = QListWidgetItem(heading + "\n" + clean_body)
        item.setData(Qt.UserRole + 1, dict(
            time=raw_time[:5],
            title=clean_body,
            subtitle=" · ".join(subtitle_parts),
            date=detail_line,
        ))
        self.entries_list.addItem(item)
        while self.entries_list.count() > MAX_JOURNAL_ITEMS:
            self.entries_list.takeItem(0)
        if self.empty_journal.isVisible():
            self.empty_journal.hide()
            self.entries_list.show()
        if stick_bottom:
            self.entries_list.scrollToBottom()
