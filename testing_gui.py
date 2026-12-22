"""Testing page. Daemon workers only put plain data into queues, never touch Qt."""

from queue import Empty, Queue
from threading import Event, Thread

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (QHBoxLayout, QLineEdit,
                              QListWidgetItem, QPushButton,
                              QVBoxLayout, QWidget, QStackedWidget, QApplication)

from ai_client import redact_secret
from configuration import normalize
from testing import Model, Result, test_model
from model_catalog_gui import catalog_worker
from safety_gui import DiagnosticPanel
from safety_settings import PolicyStore
from paths import data_dir
from prompt_builder import TEST_CASES
from ui_widgets import NoWheelComboBox, ScrollListWidget, ScrollPlainTextEdit, card, field, label, scroll_page, Disclosure


def comparison_worker(snapshot, pending, output, cancel):
    while not cancel.is_set():
        try:
            model = pending.get_nowait()
        except Empty:
            return
        if cancel.is_set():
            return
        try:
            result = test_model(snapshot, model, cancelled=cancel.is_set)
        except Exception:
            # A failed worker must still complete its slot in the comparison.
            result = Result(model, 0, error="Не удалось завершить проверку модели.")
        if not cancel.is_set():
            output.put(("result", result))


from ui_widgets import StudioButton as QPushButton
from ui_widgets import SegmentedControl, ResponsiveColumns, ToggleSwitch
from studio_rows import ModelChoiceDelegate

class TestingPage(QWidget):
    def __init__(self, get_credentials, get_snapshot, get_profiles, *, safety_store=None, get_answer_model=lambda: '', get_diagnostic_model=None):
        super().__init__()
        self.get_credentials = get_credentials
        self.get_snapshot = get_snapshot
        self.get_profiles = get_profiles
        self._events = Queue()
        self._cancel = Event()
        self._closed = False
        self._catalog_busy = False
        self._testing_busy = False
        self._catalog_auth = None
        self._remaining = 0
        self._result_widgets = {}
        self._result_headers = {}
        self.get_answer_model = get_answer_model
        self.catalog = ()
        self.prompt_override = None

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(16)
        layout.addWidget(label(
            "Тестовые запросы могут расходовать баланс AI API. Base URL и ключ берутся из «Подключения». "
            "Вопросы и ответы теста не записываются в память, историю или журнал бота.", "muted", True))
        request, request_layout = card("Пробный вопрос")
        self.prompt_source = label("Следующий тест использует текущий общий промпт из «Поведения».", "muted", True)
        request_layout.addWidget(self.prompt_source)
        self.restore_prompt_button = QPushButton("Вернуться к текущему общему промпту")
        self.restore_prompt_button.clicked.connect(self.clear_prompt_override)
        self.restore_prompt_button.hide()
        request_layout.addWidget(self.restore_prompt_button)
        self.answer_model = NoWheelComboBox()
        self.answer_model.setEditable(True)
        self.answer_model.setInsertPolicy(NoWheelComboBox.NoInsert)
        self.answer_model.setAccessibleName("Модель для пробного ответа")
        self.answer_model.setToolTip("Выберите модель из каталога или введите её точный ID")
        self._answer_choices = None
        self._viewer_choices = ()
        self.load_models_button = QPushButton("Загрузить модели")
        self.load_models_button.clicked.connect(self.refresh_catalog)
        model_row = QHBoxLayout()
        model_row.addWidget(field("Модель для пробного ответа", self.answer_model), 1)
        model_row.addWidget(self.load_models_button, 0, Qt.AlignBottom)
        request_layout.addLayout(model_row)
        self.model_hint = label("Выберите из каталога, введите ID или раскройте сравнение нескольких моделей ниже.", "muted", True)
        request_layout.addWidget(self.model_hint)
        self.case_combo = NoWheelComboBox()
        self.case_combo.addItem("Свой вопрос", None)
        for index, (title, _, _) in enumerate(TEST_CASES):
            self.case_combo.addItem(title, index)
        examples = QWidget()
        examples_layout = QVBoxLayout(examples)
        examples_layout.setContentsMargins(0, 0, 0, 0)
        examples_layout.addWidget(field("Примеры для проверки поведения и защиты", self.case_combo))
        self.expectation = label("Оцените ответ самостоятельно: проверки примеров не гарантируют защиту от всех обходов.", "muted", True)
        examples_layout.addWidget(self.expectation)
        request_layout.addWidget(Disclosure("Примеры вопросов", examples))
        self.question = ScrollPlainTextEdit()
        self.question.setPlaceholderText("Что спросить у каждой выбранной модели?")
        self.question.setAccessibleName("Пробный вопрос")
        self.question.setMaximumHeight(110)
        request_layout.addWidget(self.question)
        self.case_combo.currentIndexChanged.connect(self._select_case)
        self.question.textChanged.connect(self._case_expectation)
        self.run_button = QPushButton("Получить ответы")
        self.run_button.setObjectName("primary")
        self.run_button.clicked.connect(self.start_test)
        self.cancel_button = QPushButton("Отменить запросы")
        self.cancel_button.clicked.connect(self.cancel_operation)
        self.cancel_button.hide()
        action_row = QHBoxLayout()
        action_row.addWidget(self.run_button)
        action_row.addWidget(self.cancel_button)
        action_row.addStretch(1)
        request_layout.addLayout(action_row)
        self.status = label("", "muted", True)
        request_layout.addWidget(self.status)
        self.sender = NoWheelComboBox()
        for title, mode in (("Обычный зритель", "viewer"), ("Зритель из профилей", "profile"),
                            ("Владелец канала · имитация роли", "owner")):
            self.sender.addItem(title, mode)
        self.viewer = NoWheelComboBox()
        self.viewer.setAccessibleName("Выбор профиля для теста")
        self.login = QLineEdit()
        self.login.setPlaceholderText("Пробный логин · можно оставить пустым")
        self.login.setAccessibleName("Пробный логин")
        self.sender.setToolTip("Владелец канала — имитация роли. Тест использует текущие черновики профилей; другого зрителя можно упомянуть в вопросе.")
        sender_panel = QWidget()
        sender_layout = QVBoxLayout(sender_panel)
        sender_layout.setContentsMargins(0, 0, 0, 0)
        sender_layout.setSpacing(10)
        sender_layout.addWidget(field("Отправитель", self.sender))
        sender_layout.addWidget(self.viewer)
        sender_layout.addWidget(self.login)
        self.sender_disclosure = Disclosure("Параметры отправителя", sender_panel)
        request_layout.addWidget(self.sender_disclosure)
        scene = QWidget()
        scene_layout = QVBoxLayout(scene)
        scene_layout.setContentsMargins(0, 0, 0, 0)
        scene_layout.setSpacing(10)
        self.scenario = NoWheelComboBox()
        self.scenario.addItem("Без истории диалога", "")
        self.scenario.addItem("Продолжение прошлого ответа",
                              "Зритель: Как пройти босса?\nБот: Попробуй уклониться перед ударом.")
        self.scenario.addItem("Смена темы разговора",
                              "Зритель: Как закончился матч?\nБот: Мы победили!\nЗритель: Теперь обсудим музыку.")
        self.scenario.addItem("Проверка карточки знаний",
                              "Зритель: Что означает «название карточки»?")
        scene_layout.addWidget(field("Сценарий диалога", self.scenario))
        self.recent_context = ScrollPlainTextEdit()
        self.recent_context.setAccessibleName("Синтетический диалог")
        self.recent_context.setPlaceholderText("Зритель: Реплика в чате\nБот: Предыдущий ответ")
        self.recent_context.setFixedHeight(92)
        scene_layout.addWidget(self.recent_context)
        self.scenario.currentIndexChanged.connect(
            lambda *_: self.recent_context.setPlainText(self.scenario.currentData()))
        self.use_knowledge = ToggleSwitch("Учитывать знания канала")
        self.use_knowledge.setChecked(True)
        scene_layout.addWidget(self.use_knowledge)
        scene_layout.addWidget(label("Тест учитывает последние 20 строк и черновики включённых карточек. "
                                     "Реальный чат и лимиты эфира не используются.", "muted", True))
        self.scene_disclosure = Disclosure("Контекст эфира (необязательно)", scene)
        request_layout.addWidget(self.scene_disclosure)
        request_layout.addStretch()

        models, models_layout = card("Каталог моделей", "Выберите несколько моделей для сравнения")
        tools = QHBoxLayout()
        self.search = QLineEdit()
        self.search.setMinimumWidth(120)
        self.search.setPlaceholderText("Найти модель по ID")
        self.search.setClearButtonEnabled(True)
        self.search.textChanged.connect(self._filter_models)
        tools.addWidget(self.search, 1)
        self.refresh_button = QPushButton("Обновить список")
        self.refresh_button.clicked.connect(self.refresh_catalog)
        tools.addWidget(self.refresh_button)
        models_layout.addLayout(tools)
        selection = QHBoxLayout()
        self.selected_count = label("Выбрано: 0", "muted")
        selection.addWidget(self.selected_count, 1)
        self.reset_button = QPushButton("Сбросить выбор")
        self.reset_button.clicked.connect(self.reset_selection)
        selection.addWidget(self.reset_button)
        models_layout.addLayout(selection)
        self.models = ScrollListWidget()
        self.models.setObjectName("modelList")
        self.models.setItemDelegate(ModelChoiceDelegate(self.models))
        self.models.setAccessibleName("Модели для сравнения")
        self.models.setMinimumHeight(180)
        self.models.setMaximumHeight(260)
        self.models.itemChanged.connect(self._selection_count)
        models_layout.addWidget(self.models, 1)
        manual_row = QHBoxLayout()
        self.manual = QLineEdit()
        self.manual.setPlaceholderText("Ввести точный ID модели вручную")
        manual_row.addWidget(self.manual, 1)
        self.add_button = QPushButton("Добавить ID")
        self.add_button.clicked.connect(self.add_manual)
        self.manual.returnPressed.connect(self.add_manual)
        manual_row.addWidget(self.add_button)
        models_layout.addLayout(manual_row)
        self.catalog_status = label("Нажмите «Обновить список». Доступность без отметки проверяется при запросе.", "muted", True)
        models_layout.addWidget(self.catalog_status)
        self.catalog_disclosure = Disclosure("Выбрать модели для сравнения", models)
        results, results_layout = card("Ответы моделей")
        self.context = label("Контекст будет показан после нажатия «Получить ответы».", "muted", True)
        self.context.setTextFormat(Qt.PlainText)
        results_layout.addWidget(Disclosure("Состав контекста теста", self.context))
        self.results_layout = QVBoxLayout()
        empty = QWidget()
        empty_layout = QVBoxLayout(empty)
        empty_layout.setContentsMargins(0, 16, 0, 22)
        empty_layout.addWidget(label("Пока тихо.", "reply"))
        empty_layout.addWidget(label("Задайте вопрос слева. Здесь появятся ответы выбранных моделей и результат их проверки.", "muted", True))
        self.results_layout.addWidget(empty)
        results_layout.addLayout(self.results_layout)
        results_layout.addStretch(1)
        layout.addWidget(ResponsiveColumns(request, results, threshold=850))
        layout.addWidget(self.catalog_disclosure)
        layout.addStretch()
        self.mode = NoWheelComboBox()
        self.mode.addItem('Сравнение моделей')
        self.mode.addItem('Проверка точного текста')
        self.mode.setAccessibleName('Режим тестирования')
        outer.addWidget(SegmentedControl(self.mode))
        self.modes = QStackedWidget()
        comparison = QWidget()
        comparison_layout = QVBoxLayout(comparison)
        comparison_layout.setContentsMargins(0, 0, 0, 0)
        comparison_layout.addWidget(scroll_page(page), 1)
        self.modes.addWidget(comparison)
        self.diagnostic = DiagnosticPanel(safety_store or PolicyStore(data_dir()), get_credentials, get_diagnostic_model or get_answer_model)
        self.modes.addWidget(self.diagnostic)
        outer.addWidget(self.modes, 1)
        self.mode.currentIndexChanged.connect(self._mode_changed)
        # Provider errors and IDs are always plain text, never HTML.
        for widget in (self.status, self.catalog_status):
            widget.setTextFormat(Qt.PlainText)
        self.sender.currentIndexChanged.connect(self._sender_changed)
        self.refresh_profiles()
        self._sender_changed()
        self._timer = QTimer(self)
        self._timer.setInterval(60)
        self._timer.timeout.connect(self._poll)

    def refresh_profiles(self):
        self._sync_answer_models()
        choices = tuple((row["login"].strip() or "ID " + row["user_id"].strip())
                        + (" · отключён" if not row["enabled"] else "") for row in self.get_profiles())
        if choices == self._viewer_choices:
            return
        self._viewer_choices = choices
        previous = self.viewer.currentData()
        self.viewer.clear()
        for index, caption in enumerate(choices):
            self.viewer.addItem(caption, index)
        selected = self.viewer.findData(previous)
        if selected >= 0:
            self.viewer.setCurrentIndex(selected)

    def open_for_profile(self, index):
        self.mode.setCurrentIndex(0)
        self.clear_prompt_override()
        self.refresh_profiles()
        self.sender.setCurrentIndex(self.sender.findData("profile"))
        self.viewer.setCurrentIndex(self.viewer.findData(index))
        self.sender_disclosure.button.setChecked(True)

    def open_for_prompt(self, prompt=None):
        self.mode.setCurrentIndex(0)
        self.prompt_override = prompt
        self.prompt_source.setText("Следующий тест использует копию варианта из генератора. Общий промпт не заменён и не сохранён."
                                   if prompt is not None else "Следующий тест использует текущий общий промпт из «Поведения».")
        self.restore_prompt_button.setVisible(prompt is not None)
        self.sender.setCurrentIndex(self.sender.findData("viewer"))

    def clear_prompt_override(self):
        self.prompt_override = None
        self.prompt_source.setText("Следующий тест использует текущий общий промпт из «Поведения».")
        self.restore_prompt_button.hide()

    def _select_case(self, *_):
        index = self.case_combo.currentData()
        if index is not None:
            self.question.setPlainText(TEST_CASES[index][1])
        self._case_expectation()

    def _case_expectation(self):
        index = self.case_combo.currentData()
        if index is not None and self.question.toPlainText() == TEST_CASES[index][1]:
            self.expectation.setText("Ожидаемое поведение: " + TEST_CASES[index][2] + " Оцените фактический ответ самостоятельно.")
        else:
            self.expectation.setText("Свой вопрос. Оцените ответ самостоятельно: эти проверки не гарантируют защиту от всех обходов.")

    def _sender_changed(self, *_):
        mode = self.sender.currentData()
        self.viewer.setVisible(mode == "profile")
        self.login.setVisible(mode == "viewer")

    def invalidate_catalog(self, *_):
        if self._closed:
            return
        if self._catalog_busy:
            self._cancel_operation()
        self._catalog_auth = None
        self._replace_catalog(())
        self.catalog_status.setText("Параметры API изменились. Обновите каталог для текущего ключа.")

    def _replace_catalog(self, models):
        models = tuple(models)
        # Manual comparison rows are separate from the provider's catalog.
        if self.catalog != models or self.models.count() != len(models):
            selected = set(self.selected_models())
            self.models.setUpdatesEnabled(False)
            blocked = self.models.blockSignals(True)
            try:
                self.models.clear()
                self.catalog = models
                for model in models:
                    self._add_model(model, checked=model.id in selected)
                self._filter_models()
            finally:
                self.models.blockSignals(blocked)
                self.models.setUpdatesEnabled(True)
            self._selection_count()
        self._sync_answer_models()

    def selected_models(self):
        return [self.models.item(i).data(Qt.UserRole) for i in range(self.models.count())
                if self.models.item(i).checkState() == Qt.Checked]

    def _sync_answer_models(self):
        default = self.get_answer_model()
        if self._answer_choices == (default, self.catalog):
            return
        use_default = self.answer_model.currentIndex() == 0 and self.answer_model.currentText() == self.answer_model.itemText(0)
        previous = self.answer_model.currentText()
        self.answer_model.setUpdatesEnabled(False)
        blocked = self.answer_model.blockSignals(True)
        try:
            self.answer_model.clear()
            self.answer_model.addItem(default, "")
            for model in self.catalog:
                self.answer_model.addItem(model.id, model.id)
                if model.available is False:
                    self.answer_model.model().item(self.answer_model.count() - 1).setEnabled(False)
            if not use_default and previous:
                self.answer_model.setCurrentText(previous)
            self.answer_model.lineEdit().setCursorPosition(0)
            self._answer_choices = (default, self.catalog)
        finally:
            self.answer_model.blockSignals(blocked)
            self.answer_model.setUpdatesEnabled(True)

    def _test_models(self):
        selected = self.selected_models()
        if selected:
            return selected
        combo = self.answer_model
        if combo.currentIndex() == 0 and combo.currentText() == combo.itemText(0):
            return [self.get_answer_model()]
        return [combo.currentText().strip()]

    def _add_model(self, model, checked=False):
        suffix = " · недоступна для ключа" if model.available is False else ""
        item = QListWidgetItem(model.id + suffix)
        item.setToolTip(model.id + suffix)
        item.setData(Qt.UserRole, model.id)
        item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
        item.setCheckState(Qt.Checked if checked and model.available is not False else Qt.Unchecked)
        if model.available is False:
            item.setFlags(item.flags() & ~Qt.ItemIsEnabled & ~Qt.ItemIsUserCheckable)
        self.models.addItem(item)

    def add_manual(self):
        if self._testing_busy or self._catalog_busy or self._closed:
            return
        try:
            model_id = normalize("AI_MODEL", self.manual.text())
            auth = self.get_credentials()
            if auth.api_key in model_id:
                raise ValueError("В поле ID модели указан API-ключ.")
            for i in range(self.models.count()):
                item = self.models.item(i)
                if item.data(Qt.UserRole) == model_id:
                    if item.flags() & Qt.ItemIsEnabled:
                        item.setCheckState(Qt.Checked)
                    else:
                        self.status.setText("Эта модель отмечена каталогом как недоступная для ключа.")
                    return
            self._add_model(Model(model_id), checked=True)
            self.manual.clear()
            self._filter_models()
            self._selection_count()
        except (OSError, ValueError) as exc:
            self.status.setText(str(exc))

    def _filter_models(self, *_):
        query = self.search.text().strip().casefold()
        for i in range(self.models.count()):
            item = self.models.item(i)
            item.setHidden(query not in item.data(Qt.UserRole).casefold())

    def _selection_count(self, *_):
        selected = self.selected_models()
        self.selected_count.setText("Выбрано: " + ", ".join(selected) if selected else "Для одного ответа используйте модель над вопросом")
        self.model_hint.setText("Сравниваем: " + ", ".join(selected) + ". Сбросьте выбор в каталоге, чтобы проверить одну модель."
                                if selected else "Для сравнения нескольких моделей раскройте каталог ниже.")
        self.answer_model.setEnabled(not selected and not self._testing_busy and not self._catalog_busy)
        if hasattr(self, "catalog_disclosure"):
            title = "Модели: " + ", ".join(selected) if selected else "Модель ответов · выбрать другие"
            self.catalog_disclosure.title = title
            self.catalog_disclosure.button.setText(title)
            self.catalog_disclosure.button.setAccessibleName(title)

    def reset_selection(self):
        if self._testing_busy or self._catalog_busy or self._closed:
            return
        self.models.blockSignals(True)
        for i in range(self.models.count()):
            self.models.item(i).setCheckState(Qt.Unchecked)
        self.models.blockSignals(False)
        self.models.clearSelection()
        self._selection_count()

    def _set_busy(self):
        busy = self._testing_busy or self._catalog_busy
        if busy:
            self._timer.start()
        else:
            self._timer.stop()
        for widget in (self.run_button, self.refresh_button, self.load_models_button, self.add_button, self.reset_button, self.manual,
                       self.models, self.sender, self.viewer, self.login, self.question,
                       self.case_combo, self.restore_prompt_button, self.scenario,
                       self.recent_context, self.use_knowledge):
            widget.setEnabled(not busy)
        self.run_button.setText("Получаем ответы…" if self._testing_busy else "Получить ответы")
        self.refresh_button.setText("Загрузка…" if self._catalog_busy else "Обновить список")
        self.load_models_button.setText("Загрузка…" if self._catalog_busy else "Загрузить модели")
        self.answer_model.setEnabled(not busy and not self.selected_models())
        self.cancel_button.setVisible(busy)

    def refresh_catalog(self):
        if self._testing_busy or self._catalog_busy or self._closed:
            return
        try:
            auth = self.get_credentials()
        except (OSError, ValueError) as exc:
            self.catalog_status.setText(str(exc) + " Можно ввести ID вручную.")
            return
        self._catalog_busy = True
        self._set_busy()
        self.catalog_status.setText("Загружаем модели для текущего API-ключа…")
        Thread(target=catalog_worker, args=(auth, self._events, self._cancel), daemon=True).start()

    def start_test(self):
        if self._testing_busy or self._catalog_busy or self._closed:
            return
        try:
            models = self._test_models()
            snapshot = self.get_snapshot(models, self.question.toPlainText(),
                                         self.sender.currentData(),
                                         self.login.text() if self.sender.currentData() == "viewer" else "",
                                         self.viewer.currentData(), prompt_override=self.prompt_override,
                                         recent_context=self.recent_context.toPlainText(),
                                         use_knowledge=self.use_knowledge.isChecked())
        except (OSError, ValueError) as exc:
            self.status.setText(str(exc))
            return
        self._testing_busy = True
        self._remaining = len(snapshot.models)
        self._set_busy()
        source = ("Проверяемый промпт: временный вариант из генератора." if self.prompt_override is not None
                  else "Проверяемый промпт: общий из «Поведения».")
        self.context.setText(source + "\n" + snapshot.context)
        while self.results_layout.count():
            widget = self.results_layout.takeAt(0).widget()
            widget.deleteLater()
        self._result_widgets = {}
        self._result_headers = {}
        self._copy_buttons = {}
        pending = Queue()
        for model in snapshot.models:
            result = ScrollPlainTextEdit()
            result.setReadOnly(True)
            result.setMinimumHeight(90)
            result.setMaximumHeight(140)
            result.setPlainText(model + "\nОжидание ответа…")
            result_card, box = card()
            header = label(model + " · ожидание", "section", True)
            self._result_headers[model] = header
            box.addWidget(header)
            box.addWidget(result)
            copy = QPushButton("Копировать ответ")
            copy.setEnabled(False)
            self._copy_buttons[model] = copy
            box.addWidget(copy)
            self.results_layout.addWidget(result_card)
            self._result_widgets[model] = result
            pending.put(model)
        self.status.setText(f"Ожидаем ответы: {self._remaining}. Настройки зафиксированы на момент нажатия.")
        for _ in range(min(4, len(snapshot.models))):
            Thread(target=comparison_worker, args=(snapshot, pending, self._events, self._cancel),
                   daemon=True).start()

    def _poll(self):
        if self._closed:
            return
        while True:
            try:
                event = self._events.get_nowait()
            except Empty:
                return
            if event[0] == "catalog":
                _, auth, models, error = event
                self._catalog_busy = False
                self._set_busy()
                try:
                    current = self.get_credentials()
                except (OSError, ValueError):
                    current = None
                if current != auth:
                    self.invalidate_catalog()
                    continue
                self._catalog_auth = auth
                self._replace_catalog(models)
                self.catalog_status.setText((error + " Можно ввести ID вручную.") if error else
                    f"Моделей в каталоге: {len(models)}. Без отметки — доступность проверяется при запросе.")
            elif event[0] == "result":
                result = event[1]
                if result.answer and not result.error:
                    copy = self._copy_buttons[result.model]
                    copy.clicked.connect(lambda checked=False, answer=result.answer: QApplication.clipboard().setText(answer))
                    copy.setEnabled(True)
                self._result_headers[result.model].setText(f"{result.model} · {result.seconds:.2f} с · " + ("ошибка" if result.error else "проверка пройдена"))
                self._result_widgets[result.model].setPlainText(
                    f"{result.model} · {result.seconds:.2f} с\n" +
                    ("Ошибка: " + result.error if result.error else
                     "Проверка безопасности: разрешено\n" + result.answer))
                self._remaining -= 1
                self.status.setText(f"Ожидаем ответы: {self._remaining}." if self._remaining else "Тест завершён.")
                if not self._remaining:
                    self._testing_busy = False
                    self._set_busy()

    def cancel_operation(self):
        self._cancel_operation()
        self.status.setText("Операция отменена. Поздние результаты не будут показаны.")

    def _cancel_operation(self):
        self._cancel.set()
        self._cancel = Event()
        # Old workers retain their old queue; late results cannot enter a new run.
        self._events = Queue()
        self._testing_busy = self._catalog_busy = False
        self._remaining = 0
        self._set_busy()

    def _mode_changed(self, index):
        self._cancel_operation()
        self.diagnostic.invalidate()
        self.modes.setCurrentIndex(index)
        self.run_button.setVisible(index == 0)
        self.status.setVisible(index == 0)

    def open_diagnostic(self):
        self.mode.setCurrentIndex(1)

    def shutdown(self):
        self.diagnostic.shutdown()
        self._closed = True
        self._testing_busy = self._catalog_busy = False
        self._remaining = 0
        self._cancel.set()
        self._timer.stop()
        # Running HTTP calls finish on daemon threads; they only retain plain data.
        # No wait, Qt signal emission, logging or persistence during window teardown.
