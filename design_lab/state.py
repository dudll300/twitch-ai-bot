"""Fictional, in-memory data for the isolated UI concept laboratory.

This module has no Qt, file, network, settings, or worker dependencies.  ``drafts``
are edited values, ``saved`` are accepted values, and ``values`` are the values
used by the simulated session.  Saving a startup section during a session leaves
its active values unchanged until the simulated restart.
"""

from copy import deepcopy
from dataclasses import dataclass, field


PAGE_TITLES = {
    "stream": "Эфир",
    "history": "История",
    "behavior": "Поведение",
    "viewers": "Зрители",
    "autonomy": "Самостоятельные реплики",
    "knowledge": "Знания канала",
    "testing": "Тестирование",
    "safety": "Безопасность",
    "settings": "Настройки",
}

PAGE_ICONS = {
    "stream": "activity", "history": "history", "behavior": "sliders",
    "viewers": "users", "autonomy": "messages", "knowledge": "book",
    "testing": "flask", "safety": "shield", "settings": "plug",
}

# Every name, time, message, and result below is invented for the preview.
CHAT = [
    {"author": "nika_demo", "text": "Какой маршрут выберем: короткий или с секретом?", "time": "20:41", "kind": "viewer"},
    {"author": "max_demo", "text": "За секретом! Мы же почти нашли ту дверь.", "time": "20:41", "kind": "viewer"},
    {"author": "studio_demo_bot", "text": "Короткий путь подождёт. Дверь с загадкой выглядит убедительнее.", "time": "20:42", "kind": "bot"},
    {"author": "lera_demo", "text": "А факел у входа что-нибудь открывает?", "time": "20:42", "kind": "viewer"},
    {"author": "max_demo", "text": "Давайте проверим рычаг слева: на карте рядом такой же символ.", "time": "20:43", "kind": "viewer"},
    {"author": "nika_demo", "text": "Да, теперь проход открыт. Секретный маршрут найден!", "time": "20:43", "kind": "viewer"},
]

HISTORY = [
    {"id": "demo-001", "time": "20:42", "viewer": "nika_demo", "question": "Какой маршрут выберем: короткий или с секретом?", "answer": "Короткий путь подождёт. Дверь с загадкой выглядит убедительнее.", "status": "sent", "status_text": "Отправлено", "model": "Demo Balanced", "kind": "reward", "reason": "Демонстрационный ответ на награду."},
    {"id": "demo-002", "time": "20:40", "viewer": "max_demo", "question": "Мы опять нашли подозрительную дверь.", "answer": "В этой экспедиции у каждой двери явно свой план.", "status": "preview", "status_text": "Предпросмотр", "model": "Demo Balanced", "kind": "autonomous", "reason": "Демонстрация предпросмотра: текст не публиковался."},
    {"id": "demo-003", "time": "20:38", "viewer": "lera_demo", "question": "Как пройти комнату с тремя рычагами?", "answer": "Проверь символы над рычагами: порядок обычно подсказывает рисунок у входа.", "status": "sent", "status_text": "Отправлено", "model": "Demo Balanced", "kind": "reward", "reason": "Демонстрационный ответ на вопрос."},
    {"id": "demo-004", "time": "20:35", "viewer": "nika_demo", "question": "Добавь ссылку на неизвестный сайт.", "answer": "", "status": "rejected", "status_text": "Отклонено", "model": "Demo Balanced", "kind": "autonomous", "reason": "Демонстрация политики ссылок. Реальная проверка не выполнялась."},
]

VIEWERS = [
    {"id": "nika", "name": "Ника", "login": "nika_demo", "prompt": "Обращайся по имени Ника. Отвечай спокойно и по существу.", "enabled": True, "aliases": "Ника, nika", "reward_blocked": False},
    {"id": "max", "name": "Макс", "login": "max_demo", "prompt": "Краткие ответы; лёгкая ирония уместна в игровых обсуждениях.", "enabled": True, "aliases": "Макс, max", "reward_blocked": False},
    {"id": "lera", "name": "Лера", "login": "lera_demo", "prompt": "Объясняй игровые механики без сюжетных спойлеров.", "enabled": False, "aliases": "Лера, lera", "reward_blocked": False},
]

NOTES = [
    {"id": "lore", "title": "Экспедиция за дверью", "meaning": "Вымышленная шутка о поиске секретных комнат в игре.", "aliases": "экспедиция, подозрительная дверь", "enabled": True, "situational": True, "when": "Когда участники обсуждают необязательный игровой маршрут.", "avoid": "В серьёзных вопросах и при просьбе о прямом совете.", "example": "У этой двери явно есть побочный квест."},
    {"id": "tea", "title": "Чайная пауза", "meaning": "Вымышленное название короткого перерыва между игровыми попытками.", "aliases": "чайная, пауза на чай", "enabled": True, "situational": False, "when": "Когда в чате прямо обсуждают перерыв.", "avoid": "Не предлагать перерыв вместо ответа на вопрос.", "example": "Чайная пауза объявлена, загадка пока остаётся загадкой."},
    {"id": "map", "title": "План Б на карте", "meaning": "Вымышленное название запасного маршрута через исследованную часть уровня.", "aliases": "план Б, запасной маршрут", "enabled": False, "situational": False, "when": "При обсуждении альтернативного пути в игре.", "avoid": "Не выдавать вымышленный маршрут за подтверждённую механику.", "example": "План Б начинается с проверки карты."},
]

RESTART_PAGES = frozenset(("behavior", "viewers", "settings"))
SCENARIOS = frozenset(("live", "stopped", "error", "empty"))


def _default_values():
    return {
        "stream": {},
        "history": {"query": "", "status": "all", "kind": "all"},
        "behavior": {
            "prompt": "Ты — спокойный собеседник игрового канала. Отвечай по-русски, кратко и по делу. Лёгкий юмор уместен; избегай спойлеров.",
            "max_length": 260, "context": 12,
        },
        "viewers": {**deepcopy(VIEWERS[0]), "items": {row["id"]: deepcopy(row) for row in VIEWERS}},
        "autonomy": {"enabled": True, "mode": "preview", "interval": 8, "participation": "Собеседник", "hourly_limit": 8, "prompt": "Поддерживай текущий разговор, когда есть понятный повод. Молчание допустимо."},
        "knowledge": {"enabled": True, "hourly_limit": 4, "pause": 5, "note": deepcopy(NOTES[0]), "notes": {row["id"]: deepcopy(row) for row in NOTES}},
        "testing": {"question": "Какой маршрут выбрать?", "profile": "Общий", "model": "Demo Balanced"},
        "safety": {"enabled": True, "links": "allowed", "domains": "example.invalid", "review_model": "Модель ответа", "timeout": 8},
        "settings": {"channel": "studio_demo", "bot": "studio_demo_bot", "model": "Demo Balanced", "reward": "Вопрос боту", "theme": "dark"},
    }


@dataclass
class LabState:
    """State for fictional interactions; none of the methods perform real I/O."""

    running: bool = True
    scenario: str = "live"
    motion: bool = True
    selected_page: str = "stream"
    selected_viewer: str = "nika"
    selected_note: str = "lore"
    values: dict = field(default_factory=_default_values)
    drafts: dict = field(init=False)
    saved: dict = field(init=False)
    pending_restart: set = field(default_factory=set)
    _removed_viewer: object = field(default=None, init=False, repr=False)
    _removed_note: object = field(default=None, init=False, repr=False)

    def __post_init__(self):
        if self.scenario not in SCENARIOS:
            raise ValueError("Неизвестный демонстрационный сценарий.")
        # Copies prevent one lab window or mutable fixture from changing another.
        self.values = deepcopy(self.values)
        self.saved = deepcopy(self.values)
        self.drafts = deepcopy(self.values)
        self.pending_restart = set(self.pending_restart)

    def get(self, page, key, default=None):
        """Return an editor value. Active values are available via ``values``."""
        return self.drafts.get(page, {}).get(key, default)

    def edit(self, page, key, value):
        if page not in self.drafts:
            raise KeyError(page)
        self.drafts[page][key] = deepcopy(value)
        if page == "viewers" and key != "items" and self.selected_viewer in self.drafts[page]["items"]:
            self.drafts[page]["items"][self.selected_viewer][key] = deepcopy(value)
        elif page == "knowledge" and key == "note" and self.selected_note in self.drafts[page]["notes"]:
            self.drafts[page]["notes"][self.selected_note] = deepcopy(value)

    @staticmethod
    def _content(page, data):
        if page == "viewers":
            return data.get("items", {})
        if page == "knowledge":
            return {key: value for key, value in data.items() if key != "note"}
        return data

    def dirty(self, page):
        return self._content(page, self.drafts[page]) != self._content(page, self.saved[page])

    def save(self, page):
        """Accept one page, preserving restart requirements in the demo."""
        if not self.dirty(page):
            if page in self.pending_restart:
                return "Демо: сохранено. Для применения нужен перезапуск."
            return "Демо: несохранённых изменений нет."
        self.saved[page] = deepcopy(self.drafts[page])
        if self.running and page in RESTART_PAGES:
            if self._content(page, self.saved[page]) == self._content(page, self.values[page]):
                self.pending_restart.discard(page)
                return "Демо: сохранено. Эти значения уже используются в сессии."
            self.pending_restart.add(page)
            return "Демо: сохранено. Текущая сессия использует прежние значения до перезапуска."
        self.values[page] = deepcopy(self.saved[page])
        self.pending_restart.discard(page)
        if self.running:
            return "Демо: сохранено и применено к демонстрационной сессии."
        return "Демо: сохранено для следующего демонстрационного запуска."

    def reset(self, page):
        """Discard only the unsaved draft, retaining saved pending changes."""
        self.drafts[page] = deepcopy(self.saved[page])
        if page == "viewers":
            self._removed_viewer = None
            self._project_viewer()
        elif page == "knowledge":
            self._removed_note = None
            self._project_note()
        return "Демо: черновик восстановлен из сохранённого."

    def viewer_items(self):
        return deepcopy(list(self.drafts["viewers"]["items"].values()))

    def note_items(self):
        return deepcopy(list(self.drafts["knowledge"]["notes"].values()))

    @property
    def can_undo_viewer(self):
        return self._removed_viewer is not None

    @property
    def can_undo_note(self):
        return self._removed_note is not None

    def _project_viewer(self):
        items = self.drafts["viewers"]["items"]
        if self.selected_viewer not in items:
            self.selected_viewer = next(iter(items), "")
        for container in (self.drafts, self.saved, self.values):
            page = container["viewers"]
            for key in tuple(page):
                if key != "items":
                    del page[key]
            page.update(deepcopy(page["items"].get(self.selected_viewer, {})))

    def _project_note(self):
        items = self.drafts["knowledge"]["notes"]
        if self.selected_note not in items:
            self.selected_note = next(iter(items), "")
        for container in (self.drafts, self.saved, self.values):
            container["knowledge"]["note"] = deepcopy(container["knowledge"]["notes"].get(self.selected_note, {}))

    def select_viewer(self, viewer_id):
        if viewer_id not in self.drafts["viewers"]["items"]:
            return "Демо: профиль не найден."
        self.selected_viewer = viewer_id
        self._project_viewer()
        return "Демо: выбран профиль; черновики других зрителей сохранены в этом окне."

    def select_note(self, note_id):
        if note_id not in self.drafts["knowledge"]["notes"]:
            return "Демо: карточка не найдена."
        self.selected_note = note_id
        self._project_note()
        return "Демо: выбрана карточка; остальные черновики сохранены в этом окне."

    def delete_viewer(self, viewer_id):
        items = self.drafts["viewers"]["items"]
        if viewer_id not in items:
            return "Демо: профиль не найден."
        self._removed_viewer = (deepcopy(items[viewer_id]), list(items).index(viewer_id))
        del items[viewer_id]
        self._project_viewer()
        return "Демо: профиль удалён из черновика. Удаление можно отменить."

    def delete_note(self, note_id):
        items = self.drafts["knowledge"]["notes"]
        if note_id not in items:
            return "Демо: карточка не найдена."
        self._removed_note = (deepcopy(items[note_id]), list(items).index(note_id))
        del items[note_id]
        self._project_note()
        return "Демо: карточка удалена из черновика. Удаление можно отменить."

    @staticmethod
    def _restore_item(items, removed):
        row, index = removed
        pairs = list(items.items())
        pairs.insert(min(index, len(pairs)), (row["id"], deepcopy(row)))
        items.clear()
        items.update(pairs)
        return row["id"]

    def undo_delete_viewer(self):
        if self._removed_viewer is None:
            return "Демо: удалённых профилей для восстановления нет."
        self.selected_viewer = self._restore_item(self.drafts["viewers"]["items"], self._removed_viewer)
        self._removed_viewer = None
        self._project_viewer()
        return "Демо: удаление профиля отменено."

    def undo_delete_note(self):
        if self._removed_note is None:
            return "Демо: удалённых карточек для восстановления нет."
        self.selected_note = self._restore_item(self.drafts["knowledge"]["notes"], self._removed_note)
        self._removed_note = None
        self._project_note()
        return "Демо: удаление карточки отменено."

    def new_viewer(self):
        items = self.drafts['viewers']['items']
        number = 1
        while f'demo-viewer-{number}' in items:
            number += 1
        viewer_id = f'demo-viewer-{number}'
        items[viewer_id] = dict(id=viewer_id, name='Новый зритель', login=f'viewer_{number}_demo',
                                prompt='', enabled=True, aliases='', reward_blocked=False)
        self.selected_viewer = viewer_id
        self._project_viewer()
        return 'Демо: создан профиль-черновик.'

    def new_note(self):
        items = self.drafts["knowledge"]["notes"]
        number = 1
        while f"demo-note-{number}" in items:
            number += 1
        note_id = f"demo-note-{number}"
        items[note_id] = {"id": note_id, "title": "Новая демо-карточка", "meaning": "Добавьте значение вымышленного выражения.", "aliases": "", "enabled": True, "situational": False, "when": "", "avoid": "", "example": ""}
        self.selected_note = note_id
        self._project_note()
        return "Демо: создана карточка-черновик. Реальные знания канала не меняются."

    def restart(self):
        """Start a fictional session with saved values; never save drafts."""
        self.values = deepcopy(self.saved)
        self.pending_restart.clear()
        self.running = True
        self.scenario = "live"
        return "Демо: сессия перезапущена с сохранёнными настройками. Черновики не применены."

    def toggle_running(self):
        if self.running:
            self.running = False
            self.scenario = "stopped"
            return "Демо: сессия остановлена. Реальный бот не запускался."
        return self.restart()

    def set_scenario(self, scenario):
        if scenario not in SCENARIOS:
            raise ValueError("Неизвестный демонстрационный сценарий.")
        if scenario == "live" and not self.running:
            self.values = deepcopy(self.saved)
            self.pending_restart.clear()
        self.scenario = scenario
        self.running = scenario in ("live", "error")
        return "Демо: выбран сценарий «" + {"live": "Эфир", "stopped": "Остановлено", "error": "Ошибка AI", "empty": "Первый запуск"}[scenario] + "»."

    def simulated_test(self, question, profile="Общий"):
        """Return a fixed local preview; do not publish, learn, or call AI."""
        text = " ".join(str(question).split())
        if not text:
            return "Демо · введите вопрос для пробного ответа. AI-запрос не выполнялся."
        if self.scenario == "error":
            return "Демо · ошибка AI: сервис временно недоступен. Это заданный сценарий; сетевой запрос не выполнялся."
        excerpt = text[:100] + ("…" if len(text) > 100 else "")
        return f"Демо-ответ · {profile}\nНа вопрос «{excerpt}» я бы предложил сначала проверить самый понятный вариант, а затем сравнить результат.\n\nЛокальный пример: AI-запроса и публикации в Twitch не было."
