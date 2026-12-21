"""Editable channel glossary, independent from viewer profiles and bot startup."""

from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from queue import Empty, Queue
from threading import Event, Thread
import unicodedata
from uuid import uuid4

from PySide6.QtCore import Qt, Signal, QTimer
from PySide6.QtWidgets import (
    QAbstractSpinBox, QFileDialog, QGridLayout, QHBoxLayout, QLineEdit, QListWidgetItem,
    QPushButton, QStackedWidget, QVBoxLayout, QWidget, QTabWidget, QSizePolicy,
)

from ai_client import redact_secret
from autonomous_gui import NumberInput
from local_context import DOCUMENT_NAME, MAX_CARDS, document_raw, load_document, save_document, validate_document
from local_context_builder import (
    export_cards_json,
    generate_cards,
    parse_import_cards,
    prepare_card_generation,
)
from model_catalog_gui import ModelCatalogControl
from ui_widgets import (
    NoWheelComboBox, ScrollListWidget, ScrollPlainTextEdit, ToggleSwitch,
    card, field, label, scroll_page, Disclosure, MasterDetail, reveal_field,
)


def _search_text(value):
    return " ".join(unicodedata.normalize("NFKC", value).casefold().replace("ё", "е").split())


def _card_generation_worker(snapshot, output, cancel):
    try:
        result = (snapshot.auth, generate_cards(snapshot), "")
    except Exception as exc:
        result = (snapshot.auth, None, redact_secret(str(exc), snapshot.auth.api_key))
    if not cancel.is_set():
        output.put(result)


def _missing_credentials():
    raise ValueError("Сначала укажите URL и API-ключ в разделе «Подключение».")


from ui_widgets import StudioButton as QPushButton
from studio_controls import StudioTabs as QTabWidget
from studio_rows import OrbitRowDelegate
from studio_surfaces import GlowSurface
from ui_widgets import panel_badge

class LocalContextPage(QWidget):
    changed = Signal()

    def __init__(self, root, *, get_credentials=None, get_default_model=None):
        super().__init__()
        self.path = root / DOCUMENT_NAME
        self._get_credentials = get_credentials or _missing_credentials
        self._get_default_model = get_default_model or (lambda: "")
        self.saved = load_document(self.path)
        self.rows = deepcopy(document_raw(self.saved)["cards"])
        self.load_error = self.saved.error
        self._loading = True
        self._removed = None
        self._running = False
        self._ai_events = Queue()
        self._ai_cancel = Event()
        self._ai_busy = False
        self._ai_closed = False
        self._ai_candidates = []

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        content = GlowSurface()
        layout = QVBoxLayout(content)
        layout.setContentsMargins(14, 10, 14, 6)
        layout.setSpacing(10)
        system, system_layout = card()
        self.system_card = system
        system.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Maximum)
        system_layout.setContentsMargins(22, 12, 22, 12)
        self.enabled = ToggleSwitch("Включить локальный контекст")
        self.enabled.setAccessibleName("Локальный контекст включён")
        self.enabled.setChecked(self.saved.settings.enabled)
        system_row = QHBoxLayout()
        system_row.addWidget(self.enabled)
        self.state = label("", "muted", True)
        system_row.addWidget(self.state, 1)
        system_layout.addLayout(system_row)
        self.error = label("", "error", True)
        self.error.hide()
        system_layout.addWidget(self.error)
        layout.addWidget(system)

        options, options_layout = card("Частота творческих отсылок",
            "Общие ограничения для наград и самостоятельных реплик. Прямое объяснение выражения доступно даже во время паузы и не расходует эти лимиты.")
        grid = QGridLayout()
        grid.setHorizontalSpacing(24)
        grid.setVerticalSpacing(16)
        grid.setColumnStretch(0, 1)
        grid.setColumnStretch(1, 1)
        self.inputs = {}
        numeric_fields = (
            ("global_pause_seconds", "Пауза между отсылками", " с"),
            ("card_pause_seconds", "Пауза повторения одной карточки", " с"),
            ("hourly_limit", "Максимум творческих отсылок за час", ""),
        )
        for index, (key, title, suffix) in enumerate(numeric_fields):
            spin = NumberInput()
            spin.setButtonSymbols(QAbstractSpinBox.PlusMinus)
            spin.setRange(0, 2147483647)
            spin.setValue(getattr(self.saved.settings, key))
            spin.setSuffix(suffix)
            spin.setKeyboardTracking(False)
            spin.setAccessibleName(title)
            spin.valueChanged.connect(self._edited)
            self.inputs[key] = spin
            grid.addWidget(field(title, spin), index // 2, index % 2)
        self.max_per_reply = NoWheelComboBox()
        self.max_per_reply.addItem("Без творческих отсылок", 0)
        self.max_per_reply.addItem("Не больше одной", 1)
        self.max_per_reply.setCurrentIndex(self.max_per_reply.findData(self.saved.settings.max_per_reply))
        self.max_per_reply.setAccessibleName("Максимум отсылок в ответе")
        self.max_per_reply.currentIndexChanged.connect(self._edited)
        grid.addWidget(field("Максимум отсылок в ответе", self.max_per_reply), 1, 1)
        options_layout.addLayout(grid)
        options_layout.addWidget(label(
            "Ноль в лимите за час отключает творческий подбор. Счётчики пополняются только после успешной публикации: ошибки, отмены и предпросмотр их не расходуют. Перезапуск и выключение системы не сбрасывают паузы.",
            "muted", True))

        columns = QHBoxLayout()
        columns.setSpacing(20)
        left, left_layout = card("Карточки канала")
        left.setMinimumWidth(260)
        left.setMaximumWidth(330)
        heading = QHBoxLayout()
        self.count = left_layout.title_label
        self.add_button = QPushButton("+ Добавить")
        self.add_button.setProperty("variant", "quiet")
        self.add_button.clicked.connect(self.add_card)
        panel_badge(left_layout, self.add_button)
        self.search = QLineEdit()
        self.search.setPlaceholderText("Название или алиас")
        self.search.setAccessibleName("Поиск локальных карточек")
        self.search.setClearButtonEnabled(True)
        self.search.textChanged.connect(self._filter)
        left_layout.addWidget(self.search)
        io_row = QHBoxLayout()
        io_row.setSpacing(8)
        self.import_button = QPushButton("Импорт JSON")
        self.import_button.setProperty("variant", "quiet")
        self.import_button.clicked.connect(self.import_json)
        self.export_button = QPushButton("Экспорт JSON")
        self.export_button.setProperty("variant", "quiet")
        self.export_button.clicked.connect(self.export_json)
        io_row.addWidget(self.import_button, 1)
        io_row.addWidget(self.export_button, 1)
        left_layout.addLayout(io_row)
        self.io_status = label("", "muted", True)
        self.io_status.setTextFormat(Qt.PlainText)
        self.io_status.hide()
        left_layout.addWidget(self.io_status)
        self.list = ScrollListWidget()
        self.list.setProperty("presentation", "rows")
        self.list.setItemDelegate(OrbitRowDelegate(self.list, "profile"))
        self.list.setAccessibleName("Карточки локального контекста")
        self.list.setMinimumHeight(180)
        self.list.setMaximumHeight(400)
        self.list.currentRowChanged.connect(self._select)
        self.list.itemClicked.connect(lambda *_: self.master_detail.show_detail())
        left_layout.addWidget(self.list)
        self.empty_search = label("", "muted", True)
        left_layout.addWidget(self.empty_search)
        self.undo_button = QPushButton("Отменить удаление")
        self.undo_button.setProperty("variant", "quiet")
        self.undo_button.clicked.connect(self.undo_remove)
        self.undo_button.hide()
        left_layout.addWidget(self.undo_button)
        left_layout.addStretch()


        self.stack = QStackedWidget()
        empty, empty_layout = card("Словарь начинается с ваших карточек")
        empty_layout.addWidget(label(
            "Добавьте выражение и объясните его значение. Варианты написания впишите в алиасы. Готовые мемы автоматически не добавляются.",
            "muted", True))
        empty_layout.addWidget(label(
            "Для использования без прямого упоминания отдельно разрешите подбор по ситуации и опишите, когда он уместен. По умолчанию эта возможность выключена.",
            "muted", True))
        empty_layout.addStretch()
        self.stack.addWidget(scroll_page(empty, ambient=False))
        editor, editor_layout = card("Карточка")
        header = QHBoxLayout()
        self.editor_title = editor_layout.title_label
        self.card_enabled = ToggleSwitch("Активна")
        self.card_enabled.setAccessibleName("Карточка активна")
        panel_badge(editor_layout, self.card_enabled)
        self.name = QLineEdit()
        self.name.setAccessibleName("Название карточки")
        self.name.setPlaceholderText("Локальное выражение или название отсылки")
        editor_layout.addWidget(field("Название · до 80 символов", self.name))
        self.aliases = ScrollPlainTextEdit()
        self.aliases.setMinimumHeight(110)
        self.aliases.setAccessibleName("Алиасы карточки")
        self.aliases.setPlaceholderText("Один вариант на строку. Многословную фразу пишите целиком.")
        aliases_field = field("Алиасы · до 20 вариантов, до 80 символов каждый", self.aliases)
        self.meaning = ScrollPlainTextEdit()
        self.meaning.setMinimumHeight(130)
        self.meaning.setAccessibleName("Значение карточки")
        self.meaning.setPlaceholderText("Кратко объясните локальный смысл и интонацию выражения.")
        editor_layout.addWidget(field("Что означает · обязательно, до 600 символов", self.meaning))
        editor_layout.addWidget(Disclosure("Другие написания и алиасы", aliases_field))
        self.allow_situational = ToggleSwitch("Использовать по ситуации")
        self.allow_situational.setAccessibleName("Разрешить использование по ситуации без прямого упоминания")
        editor_layout.addWidget(self.allow_situational)
        editor_layout.addWidget(label(
            "Разрешает необязательную отсылку без прямого упоминания названия или алиаса. Требует описания уместной ситуации; по умолчанию выключено.",
            "muted", True))
        self.situations = ScrollPlainTextEdit()
        self.situations.setMinimumHeight(130)
        self.situations.setAccessibleName("Уместные ситуации")
        self.situations.setPlaceholderText("Свяжите отсылку с конкретной ситуацией. Одного «чат весёлый» недостаточно.")
        situations_field = field("Когда уместно · обязательно для подбора по ситуации, до 600 символов", self.situations)
        editor_layout.addWidget(situations_field)
        self.allow_situational.toggled.connect(situations_field.setVisible)
        situations_field.setVisible(False)
        self.avoid = ScrollPlainTextEdit()
        self.avoid.setMinimumHeight(130)
        self.avoid.setAccessibleName("Когда не использовать")
        self.avoid.setPlaceholderText("Опишите оговорки: серьёзная тема, спор, нежелательный подкол и другие границы.")
        editor_layout.addWidget(Disclosure("Ограничения использования", field("Когда не использовать · до 600 символов", self.avoid)))
        self.example = ScrollPlainTextEdit()
        self.example.setMinimumHeight(100)
        self.example.setAccessibleName("Пример употребления")
        self.example.setPlaceholderText("Необязательный пример, который показывает смысл. Бот не обязан его копировать.")
        editor_layout.addWidget(Disclosure("Пример употребления", field("Пример · необязательно, до 300 символов", self.example)))
        self.remove_button = QPushButton("Удалить карточку")
        self.remove_button.setProperty("variant", "danger")
        self.remove_button.clicked.connect(self.remove_card)
        editor_layout.addWidget(self.remove_button, 0, Qt.AlignRight)
        self.stack.addWidget(scroll_page(editor, ambient=False))
        tabs = QTabWidget()
        self.master_detail = MasterDetail(left, self.stack, back_tabs=tabs)
        self.knowledge_tabs = tabs
        tabs.addTab(self.master_detail, "Карточки")
        tabs.addTab(scroll_page(self._build_ai_panel(), ambient=False), "AI-подбор")
        tabs.addTab(scroll_page(options, ambient=False), "Использование")
        layout.addWidget(tabs, 1)
        options_layout.addWidget(label(
            "До 40 карточек. Ситуационный каталог — до 10 000 символов описаний, общий контекст карточек в запросе вместе с инструкциями и резервом протокола — до 16 000. При превышении сократите описания или выключите подбор по ситуации у части карточек. Карточки добавляют входные токены AI API; дополнительных постоянных запросов для них нет.",
            "muted", True))
        actions = QHBoxLayout()
        self.hint = label("", "muted", True)
        actions.addWidget(self.hint, 1)
        self.apply_button = QPushButton("Применить")
        self.apply_button.clicked.connect(self.apply)
        actions.addWidget(self.apply_button)
        outer.addWidget(content, 1)
        outer.addLayout(actions)
        for widget in (self.name, self.aliases, self.meaning, self.situations, self.avoid, self.example):
            widget.textChanged.connect(self._store)
        self.card_enabled.toggled.connect(self._store)
        self.allow_situational.toggled.connect(self._store)
        self.enabled.toggled.connect(self._live_change)
        self._ai_timer = QTimer(self)
        self._ai_timer.setInterval(60)
        self._ai_timer.timeout.connect(self._poll_ai)
        self._rebuild(0 if self.rows else -1)
        self._loading = False
        self._update_hint()
        self.set_running(False)
        self._show_load_error()

    def _build_ai_panel(self):
        ai_card, ai_layout = card(
            "Собрать карточки через AI",
            "Вставьте список терминов, локального сленга, игр или имён других стримеров. "
            "AI один раз разберёт его в карточки и подберёт падежные формы — во время стрима лишних запросов не будет.",
        )
        self.ai_input = ScrollPlainTextEdit()
        self.ai_input.setAccessibleName("Список терминов для AI-подбора карточек")
        self.ai_input.setMinimumHeight(120)
        self.ai_input.setMaximumHeight(180)
        self.ai_input.setPlaceholderText(
            "Например:\n"
            "Свага — другой стример, друг канала\n"
            "прик — сокращение от «прикинь»\n"
            "Overwatch 2 — командный шутер; фиолы = фиолетовый ранг, хг = хайграунд"
        )
        ai_layout.addWidget(field("Черновой список · до 6 000 символов", self.ai_input))

        model_box, model_layout = card("Модель для подбора карточек")
        self.ai_model_catalog = ModelCatalogControl("", self._get_credentials, role="Модель подбора карточек")
        model_layout.addWidget(field("Модель · пусто = основная модель ответов", self.ai_model_catalog))
        model_layout.addWidget(label(
            "Запрос выполняется один раз по кнопке ниже и расходует баланс AI API. "
            "Короткие 1–2-буквенные токены, частые стоп-слова и конфликты алиасов отфильтровываются автоматически.",
            "muted", True,
        ))
        ai_layout.addWidget(Disclosure("Модель для подбора", model_box))

        ai_buttons = QHBoxLayout()
        ai_buttons.setSpacing(8)
        self.ai_generate_button = QPushButton("Собрать карточки через AI")
        self.ai_generate_button.setProperty("variant", "primary")
        self.ai_generate_button.clicked.connect(self.start_ai_generation)
        ai_buttons.addWidget(self.ai_generate_button)
        self.ai_cancel_button = QPushButton("Отменить")
        self.ai_cancel_button.setProperty("variant", "quiet")
        self.ai_cancel_button.clicked.connect(self.cancel_ai_generation)
        self.ai_cancel_button.hide()
        ai_buttons.addWidget(self.ai_cancel_button)
        ai_buttons.addStretch()
        ai_layout.addLayout(ai_buttons)

        self.ai_status = label(
            "Готовые карточки сначала появятся в предпросмотре ниже: отметьте нужные и добавьте их в черновик.",
            "muted", True,
        )
        self.ai_status.setTextFormat(Qt.PlainText)
        ai_layout.addWidget(self.ai_status)

        self.ai_preview_box = QWidget()
        preview_layout = QVBoxLayout(self.ai_preview_box)
        preview_layout.setContentsMargins(0, 6, 0, 0)
        preview_layout.setSpacing(8)
        preview_layout.addWidget(label("Предпросмотр новых карточек", "title"))
        self.ai_preview_list = ScrollListWidget()
        self.ai_preview_list.setAccessibleName("Предпросмотр карточек, собранных AI")
        self.ai_preview_list.setMinimumHeight(140)
        self.ai_preview_list.setMaximumHeight(260)
        preview_layout.addWidget(self.ai_preview_list)
        preview_actions = QHBoxLayout()
        preview_actions.setSpacing(8)
        self.ai_add_selected_button = QPushButton("Добавить выбранные в черновик")
        self.ai_add_selected_button.setProperty("variant", "primary")
        self.ai_add_selected_button.clicked.connect(self.add_selected_ai_cards)
        preview_actions.addWidget(self.ai_add_selected_button)
        self.ai_clear_preview_button = QPushButton("Очистить")
        self.ai_clear_preview_button.setProperty("variant", "quiet")
        self.ai_clear_preview_button.clicked.connect(self.clear_ai_preview)
        preview_actions.addWidget(self.ai_clear_preview_button)
        preview_actions.addStretch()
        preview_layout.addLayout(preview_actions)
        self.ai_preview_box.hide()
        ai_layout.addWidget(self.ai_preview_box)
        ai_layout.addStretch()
        return ai_card

    def invalidate_catalog(self):
        self.ai_model_catalog.invalidate()

    def _update_ai_buttons(self):
        self.ai_generate_button.setEnabled(not self._ai_busy and not self._ai_closed and len(self.rows) < MAX_CARDS)
        self.ai_generate_button.setText("Собираю карточки…" if self._ai_busy else "Собрать карточки через AI")
        self.ai_cancel_button.setVisible(self._ai_busy)

    def start_ai_generation(self):
        if self._ai_busy or self._ai_closed:
            return
        try:
            auth = self._get_credentials()
            chosen_model = self.ai_model_catalog.combo.currentText().strip() or self._get_default_model().strip()
            snapshot = prepare_card_generation(auth, chosen_model, self.ai_input.toPlainText(), self.rows)
        except Exception as exc:
            self.ai_status.setText(str(exc))
            return
        self._ai_cancel = Event()
        self._ai_events = Queue()
        self._ai_busy = True
        self._update_ai_buttons()
        self.ai_status.setText("Отправляю список в AI API и разбираю карточки…")
        Thread(target=_card_generation_worker, args=(snapshot, self._ai_events, self._ai_cancel), daemon=True).start()
        self._ai_timer.start()

    def cancel_ai_generation(self):
        self._ai_timer.stop()
        self._ai_cancel.set()
        self._ai_cancel = Event()
        self._ai_events = Queue()
        self._ai_busy = False
        self._update_ai_buttons()
        self.ai_status.setText("Подбор карточек отменён.")

    def _poll_ai(self):
        try:
            _, result, error = self._ai_events.get_nowait()
        except Empty:
            return
        self._ai_timer.stop()
        self._ai_busy = False
        self._update_ai_buttons()
        if error:
            self.ai_status.setText(error)
            return
        self._show_ai_preview(result)

    def _show_ai_preview(self, result):
        self._ai_candidates = [deepcopy(row) for row in result.cards]
        self.ai_preview_list.clear()
        for row in self._ai_candidates:
            aliases = ", ".join(row["aliases"][:6])
            if len(row["aliases"]) > 6:
                aliases += f" (+{len(row['aliases']) - 6})"
            header = f"{row['name']} · {aliases}" if aliases else row["name"]
            item = QListWidgetItem(f"{header}\n{row['meaning']}")
            item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
            item.setCheckState(Qt.Checked)
            self.ai_preview_list.addItem(item)
        self.ai_preview_box.show()
        notes = [f"Собрано карточек: {len(self._ai_candidates)}."]
        if result.warnings:
            notes.extend(result.warnings[:3])
        self.ai_status.setText(" ".join(notes))

    def clear_ai_preview(self):
        self._ai_candidates = []
        self.ai_preview_list.clear()
        self.ai_preview_box.hide()

    def add_selected_ai_cards(self):
        selected = []
        for index, row in enumerate(self._ai_candidates):
            item = self.ai_preview_list.item(index)
            if item is not None and item.checkState() == Qt.Checked:
                selected.append(row)
        if not selected:
            self.ai_status.setText("Отметьте хотя бы одну карточку для добавления.")
            return
        try:
            import json
            result = parse_import_cards(json.dumps({"cards": selected}, ensure_ascii=False), self.rows)
        except Exception as exc:
            self.ai_status.setText(str(exc))
            return
        first_new = len(self.rows)
        self.rows.extend(deepcopy(row) for row in result.cards)
        self.clear_ai_preview()
        self.search.clear()
        self._rebuild(first_new)
        self.knowledge_tabs.setCurrentIndex(0)
        self._edited()
        msg = f"Добавлено в черновик карточек: {len(result.cards)}. Нажмите «Сохранить» для применения."
        if result.warnings:
            msg += " " + " ".join(result.warnings[:2])
        self.ai_status.setText(msg)

    def export_cards_to_text(self) -> str:
        return export_cards_json(self.raw_document())

    def import_cards_from_text(self, raw_text: str):
        result = parse_import_cards(raw_text, self.rows)
        first_new = len(self.rows)
        self.rows.extend(deepcopy(row) for row in result.cards)
        self.search.clear()
        self._rebuild(first_new)
        self._edited()
        return result

    def export_json(self):
        try:
            payload = self.export_cards_to_text()
        except Exception as exc:
            self._show_error(str(exc))
            return
        target, _ = QFileDialog.getSaveFileName(
            self, "Экспорт карточек канала", str(self.path.with_name("local-context-pack.json")),
            "JSON (*.json)",
        )
        if not target:
            return
        try:
            Path(target).write_text(payload, encoding="utf-8", newline="\n")
        except OSError:
            self._show_error("Не удалось записать JSON-файл. Проверьте права доступа и свободное место.")
            return
        self.error.hide()
        self.io_status.setText(f"Экспортировано карточек: {len(self.rows)}.")
        self.io_status.show()

    def import_json(self):
        source, _ = QFileDialog.getOpenFileName(
            self, "Импорт карточек канала", str(self.path.parent), "JSON (*.json)",
        )
        if not source:
            return
        try:
            raw = Path(source).read_text(encoding="utf-8-sig")
            result = self.import_cards_from_text(raw)
        except OSError:
            self._show_error("Не удалось прочитать выбранный JSON-файл.")
            return
        except Exception as exc:
            self._show_error(str(exc))
            return
        self.error.hide()
        note = f"Импортировано карточек: {len(result.cards)}."
        if result.skipped:
            note += f" Пропущено: {result.skipped}."
        self.io_status.setText(note)
        self.io_status.show()

    def shutdown(self):
        self._ai_closed = True
        self._ai_timer.stop()
        self._ai_cancel.set()
        self.ai_model_catalog.shutdown()

    def raw_document(self):
        settings = document_raw(self.saved)["settings"]
        settings.update(enabled=self.enabled.isChecked(), max_per_reply=self.max_per_reply.currentData())
        settings.update({key: widget.value() for key, widget in self.inputs.items()})
        return {"version": 1, "settings": settings, "cards": deepcopy(self.rows)}

    @property
    def dirty(self):
        return self.raw_document() != document_raw(self.saved)

    def _update_hint(self):
        self.hint.setText("Есть несохранённые карточки или параметры — нажмите «Сохранить и применить»" if self.dirty else
                          "Карточки и параметры сохранены")

    def _edited(self, *_):
        if not self._loading:
            self._update_hint()
            self.changed.emit()

    def _show_load_error(self):
        if self.load_error:
            self.error.setText(self.load_error + " «Сохранить и применить» сохранит текущие карточки вместо повреждённого файла. До этого бот работает без локального контекста.")
            self.error.show()

    def _show_error(self, message):
        self.error.setText(message)
        self.error.show()

    def _item_text(self, row):
        return (row["name"].strip() or "Новая карточка") + "\n" + (
            "Отключена" if not row["enabled"] else
            "Понимание и подбор по ситуации" if row["allow_situational"] else "Только прямое упоминание")

    def _rebuild(self, selected):
        self.list.blockSignals(True)
        self.list.clear()
        for row in self.rows:
            item = QListWidgetItem(self._item_text(row))
            item.setToolTip("\n".join([row["name"]] + row["aliases"]))
            self.list.addItem(item)
        self.list.setCurrentRow(selected)
        self.list.blockSignals(False)
        self.count.setText(f"Карточки · {len(self.rows)}")
        self.add_button.setEnabled(len(self.rows) < MAX_CARDS)
        self.undo_button.setEnabled(self._removed is not None and len(self.rows) < MAX_CARDS)
        self._update_ai_buttons()
        self._select(selected)
        self._filter()

    def _select(self, index):
        if hasattr(self, "master_detail") and index >= 0:
            self.master_detail.show_detail()
        if index < 0 or index >= len(self.rows):
            self.stack.setCurrentIndex(0)
            return
        was_loading = self._loading
        self._loading = True
        row = self.rows[index]
        self.name.setText(row["name"])
        self.aliases.setPlainText("\n".join(row["aliases"]))
        for key in ("meaning", "situations", "avoid", "example"):
            getattr(self, key).setPlainText(row[key])
        self.card_enabled.setChecked(row["enabled"])
        self.allow_situational.setChecked(row["allow_situational"])
        self.editor_title.setText(row["name"].strip() or "Новая карточка")
        self.stack.setCurrentIndex(1)
        self._loading = was_loading

    def _store(self, *_):
        index = self.list.currentRow()
        if self._loading or index < 0 or index >= len(self.rows):
            return
        row = self.rows[index]
        row.update(name=self.name.text(), aliases=[part.strip() for part in self.aliases.toPlainText().splitlines() if part.strip()],
                   enabled=self.card_enabled.isChecked(), allow_situational=self.allow_situational.isChecked())
        row.update({key: getattr(self, key).toPlainText() for key in ("meaning", "situations", "avoid", "example")})
        self.list.item(index).setText(self._item_text(row))
        self.list.item(index).setToolTip("\n".join([row["name"]] + row["aliases"]))
        self.editor_title.setText(row["name"].strip() or "Новая карточка")
        self._filter()
        self._edited()

    def _filter(self, *_):
        needle = _search_text(self.search.text())
        visible = 0
        for index, row in enumerate(self.rows):
            found = not needle or any(needle in _search_text(value) for value in [row["name"]] + row["aliases"])
            self.list.item(index).setHidden(not found)
            visible += found
        self.empty_search.setText("Ничего не найдено. Выбранная карточка остаётся в редакторе." if self.rows and not visible else "")

    def add_card(self):
        if len(self.rows) >= 40:
            return
        self.rows.append({"id": uuid4().hex, "name": "", "aliases": [], "meaning": "", "situations": "",
                          "avoid": "", "example": "", "enabled": True, "allow_situational": False})
        self.search.clear()
        self._rebuild(len(self.rows) - 1)
        self.name.setFocus()
        self.stack.currentWidget().ensureWidgetVisible(self.name)
        self._edited()

    def remove_card(self):
        index = self.list.currentRow()
        if index < 0:
            return
        self._removed = (index, self.rows.pop(index))
        self.undo_button.show()
        self._rebuild(min(index, len(self.rows) - 1))
        self._edited()

    def undo_remove(self):
        if self._removed is None or len(self.rows) >= 40:
            return
        index, row = self._removed
        self.rows.insert(index, row)
        self._removed = None
        self.undo_button.hide()
        self.search.clear()
        self._rebuild(index)
        self._edited()

    def _live_change(self, *_):
        if self._loading:
            return
        current = load_document(self.path)
        if self.load_error or current.error:
            self.load_error = self.load_error or current.error
            self._loading = True
            self.enabled.setChecked(self.saved.settings.enabled)
            self._loading = False
            self._show_load_error()
            return
        # A live switch applies only the saved dictionary, never an unfinished card.
        snapshot = replace(current, settings=replace(current.settings, enabled=self.enabled.isChecked()))
        try:
            saved = save_document(self.path, snapshot)
        except (OSError, ValueError, TypeError):
            self._loading = True
            self.enabled.setChecked(self.saved.settings.enabled)
            self._loading = False
            self._show_error("Не удалось переключить локальный контекст. Карточки и черновики сохранены в окне; проверьте доступ к папке данных.")
            return
        self.saved = saved
        self.error.hide()
        self._edited()

    def apply(self):
        try:
            snapshot = validate_document(self.raw_document())
        except (ValueError, TypeError) as exc:
            self._show_error(str(exc))
            if self.name.isVisible() and not self.name.text().strip():
                self.name.setFocus()
                QTimer.singleShot(0, self.name, lambda: reveal_field(self.name))
            return False
        selected_id = self.rows[self.list.currentRow()]["id"] if self.list.currentRow() >= 0 else None
        try:
            saved = save_document(self.path, snapshot)
        except (OSError, ValueError, TypeError):
            self._show_error("Не удалось сохранить локальный контекст. Введённые карточки остались в окне; проверьте доступ к папке данных и повторите применение.")
            return False
        self.saved = saved
        self.rows = deepcopy(document_raw(saved)["cards"])
        self.load_error = ""
        self._removed = None
        self.undo_button.hide()
        self.error.hide()
        self._rebuild(next((index for index, row in enumerate(self.rows) if row["id"] == selected_id), -1))
        self._edited()
        return True

    def set_running(self, running):
        self._running = running
        self.state.setText(
            "Тумблер действует сразу для сохранённых карточек.")

    def revert(self):
        self.error.hide()
        self._show_load_error()
        self._loading = True
        try:
            self._removed = None
            self.undo_button.hide()
            self.rows = deepcopy(document_raw(self.saved)["cards"])
            self.enabled.setChecked(self.saved.settings.enabled)
            self.max_per_reply.setCurrentIndex(self.max_per_reply.findData(self.saved.settings.max_per_reply))
            for key, widget in self.inputs.items():
                widget.setValue(getattr(self.saved.settings, key))
            self._rebuild(0 if self.rows else -1)
        finally:
            self._loading = False
        self._edited()
