"""Native, fictional screens for the isolated design laboratory.

Only in-memory ``LabState`` is edited here.  No application settings, credentials,
provider clients, user databases, or worker modules are imported.
"""

from copy import deepcopy

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QPainter
from PySide6.QtWidgets import QHBoxLayout, QLineEdit, QSizePolicy, QSpinBox, QVBoxLayout, QWidget

from .state import CHAT, HISTORY
from .ui import (
    THEMES, box, button, check, column, combo, field, input_line, input_text,
    metric, row, text,
)


def _value(host, page, key, default=None):
    return host.state.get(page, key, default)


def _ui(host):
    """Selection/search are view state, separate from configuration drafts."""
    owner = getattr(host, "owner", host)
    if not hasattr(owner, "_screen_ui"):
        owner._screen_ui = {}
    return owner._screen_ui


def _number(value, callback, minimum, maximum, suffix=""):
    widget = QSpinBox()
    widget.setRange(minimum, maximum)
    widget.setValue(int(value))
    widget.setSuffix(suffix)
    widget.setKeyboardTracking(False)
    widget.valueChanged.connect(callback)
    return widget


def _edit_number(host, page, key, label, minimum, maximum, suffix="", hint=""):
    return field(
        label,
        _number(_value(host, page, key, minimum), lambda value: host.edit(key, value),
                minimum, maximum, suffix),
        hint,
    )


def _record(label, callback, selected=False, description=""):
    # A plain QPushButton cannot wrap its text; use a wrapping child label so
    # longer demo questions remain readable in the compact inspector layouts.
    widget = button("", callback)
    widget.setAccessibleName(label)
    widget.setProperty("role", "record")
    widget.setMinimumWidth(0)
    widget.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
    layout = QVBoxLayout(widget)
    layout.setContentsMargins(14, 12, 14, 12)
    content = text(label)
    content.setAttribute(Qt.WA_TransparentForMouseEvents)
    layout.addWidget(content)
    widget.setCheckable(True)
    widget.setChecked(selected)
    widget.setAccessibleDescription(description)
    widget.setMinimumHeight(68)
    return widget


def _state_action(host, method, *args):
    message = getattr(host.state, method)(*args)
    host.notify(message)
    host.rebuild()


def _notice(message, title="Демонстрация"):
    return box(text(message, "muted"), title=title)


def _empty(title, message, action=None):
    widgets = [text(title, "heading"), text(message, "muted")]
    if action:
        widgets.append(action)
    return box(*widgets)


class _ChatRule(QWidget):
    """A native hairline using the shared concept's separator token."""

    def __init__(self, color):
        super().__init__()
        self._color = QColor(color)
        self.setFixedHeight(1)
        self.setMinimumWidth(0)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setPen(self._color)
        painter.drawLine(0, 0, self.width(), 0)


def _chat_header(entry):
    author = text(entry["author"], "accent" if entry["kind"] == "bot" else "field")
    timestamp = text(entry["time"], "mono")
    timestamp.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
    return row(author, timestamp)


def _chat_rows(host):
    """Keep the same messages while changing their spatial/material language."""
    concept = host.concept
    separator = THEMES[concept]["line"]
    messages = []
    for index, entry in enumerate(CHAT, 1):
        body = text(entry["text"])
        if concept == "glass":
            # Glass retains chat bubbles, without a second large-card rhythm.
            message = box(_chat_header(entry), body)
            message.layout().setContentsMargins(12, 6, 12, 7)
            message.layout().setSpacing(3)
        elif concept == "orbit":
            # A compact telemetry-like row: author / conversation / timestamp.
            message_row = QWidget()
            message_row.setMinimumWidth(0)
            layout = QHBoxLayout(message_row)
            layout.setContentsMargins(0, 5, 0, 5)
            layout.setSpacing(12)
            author = text(entry["author"], "mono")
            author.setFixedWidth(126)
            timestamp = text(entry["time"], "mono")
            timestamp.setFixedWidth(43)
            timestamp.setAlignment(Qt.AlignRight | Qt.AlignTop)
            layout.addWidget(author, 0, Qt.AlignTop)
            layout.addWidget(body, 1)
            layout.addWidget(timestamp, 0, Qt.AlignTop)
            message = column(message_row, _ChatRule(separator))
            message.layout().setSpacing(5)
        else:
            content = column(_chat_header(entry), body)
            content.layout().setSpacing(3)
            if concept == "signal":
                # Numbered editorial entries, with no rounded inner surfaces.
                message_row = QWidget()
                message_row.setMinimumWidth(0)
                layout = QHBoxLayout(message_row)
                layout.setContentsMargins(0, 3, 0, 4)
                layout.setSpacing(12)
                number = text(f"{index:02}", "accent")
                number.setFixedWidth(27)
                layout.addWidget(number, 0, Qt.AlignTop)
                layout.addWidget(content, 1)
                message = column(message_row, _ChatRule(separator))
                message.layout().setSpacing(5)
            else:
                # Lumen is an open conversation, separated only by hairlines.
                message = column(content, _ChatRule(separator))
                message.layout().setSpacing(7)
        message.setMinimumHeight(58 if concept == "glass" else 55)
        messages.append(message)
    stream = column(*messages)
    stream.layout().setSpacing(8 if concept == "glass" else 7)
    return stream


def _stream(host):
    state = host.state
    if state.scenario == "empty":
        return (
            _empty("Здесь появится эфир", "Подключи канал и настрой бота, чтобы начать работу.",
                   button("Открыть подключения", lambda: host.navigate("settings"), "primary")),
            column(
                _notice("Все поля и события в этой лаборатории вымышлены. Подключение к Twitch не выполняется."),
                box(text("Twitch · не настроен", "muted"), text("AI · не настроен", "muted"),
                    title="Готовность"),
            ),
        )

    chat = box(_chat_rows(host), text("Демонстрационный поток · новые сообщения не поступают", "muted"),
               title="Чат эфира")
    last = next(item for item in HISTORY if item["status"] == "sent")
    reply = box(
        text("Последний отправленный ответ", "eyebrow"), text(last["answer"], "quote"),
        text(f"{last['viewer']} · {last['time']} · награда канала", "muted"),
        button("Посмотреть в истории", lambda: host.navigate("history"), icon="history"),
        title="Реплика бота",
    )
    queue = box(
        text("1 · max_demo", "heading"), text("Придумай название для нашего маршрута."),
        text("Награда канала · следующая", "muted"),
        text("2 · lera_demo", "heading"), text("Объясни механику без сюжетных спойлеров."),
        text("Награда канала · в ожидании", "muted"),
        title="Очередь · 2",
    )
    active = state.values["autonomy"]
    mode = "предпросмотр" if active["mode"] == "preview" else "публикация"
    participation = "выключены" if not active["enabled"] else mode
    readiness = box(
        text("Twitch · подключён" if state.running else "Twitch · сессия остановлена", "heading"),
        text("AI · демонстрационная ошибка" if state.scenario == "error" else
             ("AI · готов" if state.running else "AI · неактивен"), "muted"),
        text(f"Самостоятельные реплики · {participation}", "muted"),
        button("Настроить участие", lambda: host.navigate("autonomy")),
        title="Состояние сессии",
    )
    if state.scenario == "error":
        readiness.layout().addWidget(text("Ответы временно недоступны. Это заданный сценарий макета, а не ошибка реального сервиса.", "muted"))
    if host.concept == 'lumen':
        return column(chat, readiness), column(reply, queue)
    return chat, column(reply, queue, readiness)


def _history(host):
    view = _ui(host)
    query = str(view.get("history_query", ""))
    status = view.get("history_status", "Все статусы")
    kind = view.get("history_kind", "Все источники")
    selected = view.get("history_selected", HISTORY[0]["id"])
    selected_record = next((entry for entry in HISTORY if entry["id"] == selected), HISTORY[0])
    entries = []
    empty = text("По этим условиям ничего не найдено.", "muted")

    def choose(record_id):
        view["history_selected"] = record_id
        host.rebuild()

    for entry in HISTORY:
        label = f"{entry['time']} · {entry['viewer']} · {entry['status_text']}\n{entry['question']}"
        widget = _record(label, lambda record_id=entry["id"]: choose(record_id),
                         entry["id"] == selected_record["id"], entry["status_text"])
        entries.append((entry, widget))

    status_keys = {"Все статусы": None, "Отправлено": "sent", "Предпросмотр": "preview", "Отклонено": "rejected"}
    kind_keys = {"Все источники": None, "Награды": "reward", "Самостоятельные": "autonomous"}

    def apply_filter():
        current_query = str(view.get("history_query", "")).strip().casefold()
        current_status = status_keys[view.get("history_status", "Все статусы")]
        current_kind = kind_keys[view.get("history_kind", "Все источники")]
        visible = 0
        for entry, widget in entries:
            haystack = " ".join((entry["viewer"], entry["question"], entry["answer"])).casefold()
            show = ((not current_query or current_query in haystack)
                    and (current_status is None or entry["status"] == current_status)
                    and (current_kind is None or entry["kind"] == current_kind))
            widget.setVisible(show)
            visible += show
        empty.setVisible(visible == 0)

    def filter_value(key, value):
        view[key] = value
        apply_filter()

    filters = column(
        input_line(query, lambda value: filter_value("history_query", value), "Поиск по вопросу, ответу или зрителю"),
        row(combo(list(status_keys), status, lambda value: filter_value("history_status", value)),
            combo(list(kind_keys), kind, lambda value: filter_value("history_kind", value))),
    )
    main = box(filters, *(widget for _, widget in entries), empty, title="История ответов")
    apply_filter()
    detail = box(
        text(selected_record["status_text"], "accent"),
        text(f"{selected_record['time']} · {selected_record['viewer']}", "mono"),
        text("Исходное сообщение", "eyebrow"), text(selected_record["question"]),
        text("Результат", "eyebrow"),
        text(selected_record["answer"] or "Ответ не опубликован.", "quote"),
        text(selected_record["reason"], "muted"),
        text(f"Модель · {selected_record['model']}", "muted"),
        title="Выбранное событие",
    )
    return main, column(detail, _notice("Это локальная история примеров. Поиск не обращается к Twitch или базе приложения."))


def _behavior(host):
    page = "behavior"
    prompt = input_text(_value(host, page, "prompt", ""), lambda value: host.edit("prompt", value), minheight=240)
    prompt.setAccessibleName("Основная инструкция бота")
    presets = {
        "Спокойно": "Ты — спокойный собеседник игрового канала. Отвечай по-русски, кратко и по делу. Избегай спойлеров.",
        "С юмором": "Отвечай кратко, с лёгким доброжелательным юмором. Поддерживай разговор, не высмеивай зрителей и избегай спойлеров.",
        "По делу": "Давай конкретные ответы по вопросу, без вступлений и повторов. Если данных недостаточно, честно скажи об этом. Избегай спойлеров.",
    }

    def preset(value):
        host.edit("prompt", value)
        prompt.setPlainText(value)
        host.notify("Шаблон добавлен в черновик. Сохрани его, когда закончишь редактирование.")

    main = box(
        text("Один характер — во всех разговорах", "heading"),
        text("Опиши тон, границы юмора и то, как отвечать на незнакомые вопросы.", "muted"),
        row(*(button(name, lambda value=value: preset(value)) for name, value in presets.items())),
        field("Основная инструкция", prompt, "Редактирование не меняет настройки работающей сессии."),
        title="Характер бота",
    )
    active = host.state.values[page]
    aside = column(
        box(_edit_number(host, page, "max_length", "Максимум символов", 80, 500),
            _edit_number(host, page, "context", "Сообщений контекста", 0, 50),
            title="Параметры ответа"),
        box(text(f"Сейчас: до {active['max_length']} символов", "heading"),
            text(f"Контекст: {active['context']} сообщений", "muted"),
            text("Сохранённые изменения этой вкладки используются после перезапуска бота.", "muted"),
            title="В текущей сессии"),
        button("Оценить пример", lambda: host.navigate("testing"), icon="flask"),
    )
    return main, aside


def _viewers(host):
    state = host.state
    view = _ui(host)
    people = state.viewer_items()
    selected = state.selected_viewer
    person = next((entry for entry in people if entry["id"] == selected), None)
    entries = []
    empty = text("Зрители не найдены.", "muted")
    for entry in people:
        widget = _record(f"{entry['name']}\n@{entry['login']} · {'Профиль включён' if entry['enabled'] else 'Профиль выключен'}",
                         lambda record_id=entry["id"]: _state_action(host, "select_viewer", record_id),
                         entry["id"] == selected)
        entries.append((entry, widget))

    def search(value):
        view["viewer_query"] = value
        query = value.strip().casefold()
        count = 0
        for entry, widget in entries:
            show = query in " ".join((entry["name"], entry["login"], entry["aliases"])).casefold()
            widget.setVisible(show)
            count += show
        empty.setVisible(count == 0)

    query = str(view.get("viewer_query", ""))
    undo = button("Вернуть удалённого", lambda: _state_action(host, "undo_delete_viewer"))
    undo.setEnabled(bool(getattr(state, "can_undo_viewer", False)))
    main = box(button('Добавить зрителя', lambda: _state_action(host, 'new_viewer'), 'primary', 'users'),
               input_line(query, search, "Имя, логин или обращение"),
               *(widget for _, widget in entries), empty, undo,
               title=f"Зрители · {len(people)}")
    search(query)
    if not person:
        return main, _empty("Профиль не выбран", "Выбери зрителя из списка или верни удалённый профиль.")
    aside = box(
        field('Логин', input_line(_value(host, 'viewers', 'login', person['login']),
                                  lambda value: host.edit('login', value))),
        field("Как обращаться", input_line(_value(host, "viewers", "name", person["name"]),
                                           lambda value: host.edit("name", value))),
        field("Другие обращения", input_line(_value(host, "viewers", "aliases", ""),
                                              lambda value: host.edit("aliases", value)), "Несколько вариантов через запятую."),
        check("Использовать профиль", bool(_value(host, "viewers", "enabled", True)), lambda value: host.edit("enabled", value)),
        field("Контекст для общения", input_text(_value(host, "viewers", "prompt", ""),
                                                 lambda value: host.edit("prompt", value), minheight=160),
              "Только сведения, которые помогают разговору. Все имена в макете вымышлены."),
        check("Не отвечать на награды этого зрителя", bool(_value(host, "viewers", "reward_blocked", False)),
              lambda value: host.edit("reward_blocked", value)),
        button("Удалить профиль", lambda: _state_action(host, "delete_viewer", selected), "danger"),
        title=person["name"],
    )
    return main, aside


def _autonomy(host):
    page = "autonomy"
    mode_options = {"Только предпросмотр": "preview", "Публикация в чат": "publish"}
    mode = _value(host, page, "mode", "preview")
    mode_label = next((label for label, value in mode_options.items() if value == mode), "Только предпросмотр")
    active = host.state.values[page]
    active_mode = "предпросмотр" if active["mode"] == "preview" else "публикация"
    main = box(
        check("Самостоятельные реплики", bool(_value(host, page, "enabled", True)), lambda value: host.edit("enabled", value)),
        field("Режим участия", combo(list(mode_options), mode_label, lambda label: host.edit("mode", mode_options[label])),
              "Предпросмотр и публикация — разные режимы. Смена черновика ничего не отправляет."),
        field("Роль в разговоре", combo(["Собеседник", "Наблюдатель", "Комментатор"],
                                       _value(host, page, "participation", "Собеседник"),
                                       lambda value: host.edit("participation", value))),
        field("Инструкция для самостоятельных реплик", input_text(_value(host, page, "prompt", ""),
                                                                  lambda value: host.edit("prompt", value), minheight=190)),
        title="Участие без награды",
    )
    aside = column(
        box(_edit_number(host, page, "interval", "Пауза между попытками", 1, 60, " мин"),
            _edit_number(host, page, "hourly_limit", "Не более реплик в час", 0, 60),
            text("Ответы на награды остаются в приоритете.", "muted"), title="Ритм разговора"),
        box(text((f"Включено · {active_mode}" if active["enabled"] else "Выключено") if host.state.running else "Сессия остановлена", "heading"),
            text("Здесь показана сохранённая настройка демонстрационной сессии, а не черновик.", "muted"),
            title="Сейчас"),
        _notice("В лаборатории никакие реплики не публикуются, включая демонстрационный режим «Публикация в чат»."),
    )
    return main, aside


def _knowledge(host):
    state = host.state
    view = _ui(host)
    notes = state.note_items()
    selected = state.selected_note
    note = deepcopy(_value(host, "knowledge", "note", {}))
    entries = []
    empty = text("Заметки не найдены.", "muted")
    for entry in notes:
        widget = _record(f"{entry['title']}\n{'Используется' if entry['enabled'] else 'Выключена'} · {'По ситуации' if entry['situational'] else 'Общий контекст'}",
                         lambda record_id=entry["id"]: _state_action(host, "select_note", record_id),
                         entry["id"] == selected)
        entries.append((entry, widget))

    def search(value):
        view["note_query"] = value
        query = value.strip().casefold()
        count = 0
        for entry, widget in entries:
            show = query in " ".join((entry["title"], entry["meaning"], entry["aliases"])).casefold()
            widget.setVisible(show)
            count += show
        empty.setVisible(count == 0)

    query = str(view.get("note_query", ""))
    undo = button("Вернуть заметку", lambda: _state_action(host, "undo_delete_note"))
    undo.setEnabled(bool(getattr(state, "can_undo_note", False)))
    main = column(
        box(row(text("Контекст своего канала", "heading"),
                button("Новая заметка", lambda: _state_action(host, "new_note"), "primary")),
            input_line(query, search, "Найти заметку или выражение"),
            *(widget for _, widget in entries), empty, undo, title=f"Заметки · {len(notes)}"),
        box(check("Использовать знания канала", bool(_value(host, "knowledge", "enabled", True)), lambda value: host.edit("enabled", value)),
            row(_edit_number(host, "knowledge", "hourly_limit", "Упоминаний в час", 0, 30),
                _edit_number(host, "knowledge", "pause", "Пауза между упоминаниями", 1, 60, " мин")),
            title="Использование в разговоре"),
    )
    search(query)
    if not note or not any(entry["id"] == selected for entry in notes):
        return main, _empty("Добавь первое знание", "Название, смысл и пример помогут боту понять контекст канала.")

    def edit_note(key, value):
        updated = deepcopy(_value(host, "knowledge", "note", {}))
        updated[key] = value
        host.edit("note", updated)

    aside = box(
        field("Название", input_line(note.get("title", ""), lambda value: edit_note("title", value))),
        check("Использовать эту заметку", bool(note.get("enabled", True)), lambda value: edit_note("enabled", value)),
        field("Смысл", input_text(note.get("meaning", ""), lambda value: edit_note("meaning", value), minheight=100)),
        field("Ключевые слова", input_line(note.get("aliases", ""), lambda value: edit_note("aliases", value))),
        check("Использовать только по ситуации", bool(note.get("situational", False)), lambda value: edit_note("situational", value)),
        field("Когда уместно", input_line(note.get("when", ""), lambda value: edit_note("when", value))),
        field("Когда избегать", input_line(note.get("avoid", ""), lambda value: edit_note("avoid", value))),
        field("Пример реплики", input_text(note.get("example", ""), lambda value: edit_note("example", value), minheight=90)),
        button("Удалить заметку", lambda: _state_action(host, "delete_note", selected), "danger"),
        title="Редактор заметки",
    )
    return main, aside


def _testing(host):
    page = "testing"
    question = input_text(_value(host, page, "question", ""), lambda value: host.edit("question", value), minheight=170)
    profile_names = ["Общий"] + [entry["name"] for entry in host.state.viewer_items()]
    current_profile = _value(host, page, "profile", "Общий")
    if current_profile not in profile_names:
        current_profile = "Общий"
    result = text(str(getattr(host, "test_result", "") or "Здесь появится локальный пример ответа."), "quote")

    def show_example():
        value = question.toPlainText().strip()
        if not value:
            host.notify("Введи вопрос для демонстрационного ответа.")
            question.setFocus()
            return
        # The host owns presentation of the deterministic, local-only result.
        host.test_question(value)

    main = box(
        field("Зритель", combo(profile_names, current_profile, lambda value: host.edit("profile", value))),
        field("Вопрос", question),
        button("Показать пример", show_example, "primary", "flask"),
        text("Ввод влияет на текст демонстрационного примера. Настоящая модель не вызывается.", "muted"),
        title="Пробный вопрос",
    )
    aside = column(
        box(result, title="Демонстрационный ответ"),
        _notice("Текст не отправляется в Twitch, не попадает в память зрителей и не сохраняется в истории приложения."),
    )
    return main, aside


def _safety(host):
    page = "safety"
    policies = {"Только разрешённые домены": "allowed", "Запретить все ссылки": "blocked", "Разрешать ссылки": "all"}
    policy = next((label for label, value in policies.items() if value == _value(host, page, "links", "allowed")), "Только разрешённые домены")
    main = box(
        check("Проверять ответы перед публикацией", bool(_value(host, page, "enabled", True)), lambda value: host.edit("enabled", value)),
        field("Ссылки в ответах", combo(list(policies), policy, lambda label: host.edit("links", policies[label]))),
        field("Разрешённые домены", input_text(_value(host, page, "domains", "example.invalid"), lambda value: host.edit("domains", value), minheight=110),
              "По одному домену в строке. example.invalid — демонстрационная заглушка."),
        field("Модель проверки", combo(["Модель ответа", "Demo Fast", "Demo Balanced"],
                                        _value(host, page, "review_model", "Модель ответа"),
                                        lambda value: host.edit("review_model", value))),
        _edit_number(host, page, "timeout", "Время ожидания проверки", 1, 60, " сек"),
        title="Ограничения публикации",
    )
    aside = column(
        box(text("Личные сведения не должны попадать в публичный чат.", "heading"),
            text("Контакты, пароли и токены нельзя повторять в ответе. Память зрителя должна помогать общению, а не собирать досье.", "muted"),
            button("Проверить профили", lambda: host.navigate("viewers"), icon="users"),
            title="Приватность"),
        _notice("Переключатели демонстрируют сценарий настройки. В лаборатории не выполняется ни проверка моделью, ни публикация."),
    )
    return main, aside


def _settings(host):
    page = "settings"
    token = input_line("", lambda value: None, "Скрытый демонстрационный токен")
    token.setEchoMode(QLineEdit.EchoMode.Password)
    token.setReadOnly(True)
    token.setAccessibleName("Токен Twitch: заглушка, ввод отключён")
    token.setEnabled(False)
    api_key = input_line("", lambda value: None, "Скрытый демонстрационный ключ")
    api_key.setEchoMode(QLineEdit.EchoMode.Password)
    api_key.setReadOnly(True)
    api_key.setAccessibleName("API-ключ: заглушка, ввод отключён")
    api_key.setEnabled(False)
    main = column(
        box(field("Канал", input_line(_value(host, page, "channel", "studio_demo"), lambda value: host.edit("channel", value))),
            field("Имя бота", input_line(_value(host, page, "bot", "studio_demo_bot"), lambda value: host.edit("bot", value))),
            field("Награда для вопроса", input_line(_value(host, page, "reward", "Вопрос боту"), lambda value: host.edit("reward", value))),
            field("Токен Twitch", token, "Секреты не вводятся и не читаются в лаборатории."),
            title="Twitch"),
        box(field("Модель ответа", combo(["Demo Balanced", "Demo Fast", "Demo Creative"],
                                          _value(host, page, "model", "Demo Balanced"), lambda value: host.edit("model", value))),
            field("API-ключ", api_key),
            text("Провайдер не подключён. Это вымышленные модели для сравнения интерфейсов.", "muted"),
            title="AI"),
    )
    theme_options = {"Тёмная": "dark", "Светлая": "light"}
    theme = next((label for label, value in theme_options.items() if value == _value(host, page, "theme", "dark")), "Тёмная")
    aside = column(
        box(field("Предпочтительная тема", combo(list(theme_options), theme, lambda label: host.edit("theme", theme_options[label]))),
            text("Цветовая композиция этой лаборатории задаётся выбранным концептом Lumen, Signal или Orbit.", "muted"),
            title="Интерфейс"),
        box(text("Подключения · после перезапуска", "heading"),
            text("Сохранение не заменяет данные работающей сессии. Реальных подключений в макете нет.", "muted"),
            title="Применение изменений"),
        _notice("Ни один экран не читает файлы настроек, пользовательские профили или базу основного приложения."),
    )
    return main, aside


_BUILDERS = {
    "stream": _stream,
    "history": _history,
    "behavior": _behavior,
    "viewers": _viewers,
    "autonomy": _autonomy,
    "knowledge": _knowledge,
    "testing": _testing,
    "safety": _safety,
    "settings": _settings,
}


def build_screen(host, page):
    """Return main workspace and inspector; concept shells arrange both."""
    builder = _BUILDERS.get(page)
    if builder is None:
        return _empty("Раздел не найден", "Выбери вкладку в навигации."), QWidget()
    return builder(host)
