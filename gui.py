"""Desktop workspace for connection, behavior, viewer profiles and activity."""

import json
import sys
from time import perf_counter
from copy import deepcopy

from PySide6.QtCore import QProcess, Qt, QTimer, QUrl, QSize
from PySide6.QtGui import QCloseEvent, QDesktopServices, QIcon, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QApplication, QButtonGroup, QFrame, QGridLayout, QHBoxLayout,
    QLabel, QLineEdit, QMainWindow, QMessageBox, QPushButton,
    QStackedWidget, QVBoxLayout, QWidget,
)

from app_version import VERSION, app_title
from autonomous_gui import AutonomousPage
from configuration import AI_FALLBACK_MODELS, FIELDS, normalize, read_config, invalidate_tokens, saved_provider_key
from gui_theme import STYLE
from history_gui import HistoryPage
from local_context import validate_document
from local_context_gui import LocalContextPage
from model_catalog_gui import ModelCatalogControl, FallbackModelControl
from paths import data_dir, resource_path
from profiles import ProfileError, save_profiles
from profiles_gui import ProfilesEditor
from prompt_builder_gui import PromptBuilder
from reply_rules import ANSWER_MAX_CHARS, upgrade_generated_prompt
from settings import load_settings, load_settings_with_errors, save_settings
from studio_shell import StudioShell
from studio_dashboard import Dashboard
from studio_artwork import OrbitHeader
from studio_motion import NavigationSurface
from runtime_events import RuntimeState, PREFIX, revision_id
from process_output import ProcessLines
from ui_state import load_ui_state
from gui_theme import apply_theme
from studio_icons import studio_icon
from testing import credentials, make_snapshot, read_test_memory
from testing_gui import TestingPage
from safety_gui import SafetyPage
from safety_settings import policy_scope
from ui_widgets import ScrollPlainTextEdit, SlidingSidebar, card, field, label, menu_icon, russian_question, scroll_page, Disclosure, ResponsiveColumns, field_error, NoWheelComboBox

PAGES = (
    ("Настройки", "Подключение, оформление и помощь в работе со студией."),
    ("Поведение", "Задайте общий характер, язык и правила общения."),
    ("Зрители", "Личные инструкции для тех, кого бот должен узнавать."),
    ("Самостоятельные реплики", "Ответы и реакции по свежему разговору — с приоритетом наград."),
    ("Безопасность", "Проверки, политика публикации и понятные причины решений."),
    ("Эфир", "Состояние бота, публикация и ответы текущей сессии."),
    ("Тестирование", "Проверьте промпт и сравните модели без подключения Twitch."),
    ("Знания канала", "Выражения и отсылки, которые бот должен понимать."),
    ("История", "Сохранённые ответы, самостоятельные реплики и решения бота за все запуски."),
    ("Первая настройка", "Пять шагов до первого запуска."),
)
PAGE_CONNECTION, PAGE_BEHAVIOR, PAGE_VIEWERS, PAGE_AUTONOMOUS, PAGE_SAFETY, PAGE_ACTIVITY, PAGE_TESTING, PAGE_LOCAL_CONTEXT, PAGE_HISTORY, PAGE_SETUP = range(len(PAGES))


def available_screen_size():
    return QApplication.primaryScreen().availableGeometry().size()


from ui_widgets import StudioButton as QPushButton
from ui_widgets import StudioLinkLabel
from ui_widgets import SegmentedControl

class MainWindow(StudioShell, QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle(app_title())
        self.setWindowIcon(QIcon(str(resource_path("assets/app.ico"))))
        available = available_screen_size()
        self._expanded_minimum = QSize(min(800, available.width() - 24), min(480, available.height() - 48))
        self._collapsed_minimum = QSize(self._expanded_minimum.width(), self._expanded_minimum.height())
        self.resize(min(1240, available.width() - 24), min(860, available.height() - 48))
        self.setMinimumSize(self._expanded_minimum)
        self._sidebar_expanded = True
        self._show_nav_labels = True
        self._root = data_dir()
        self._startup_files = (".env", "prompt.txt", "profiles.json")
        self._file_versions = [self._file_version(name) for name in self._startup_files]
        self._ui_state = load_ui_state(self._root)
        if (self._root / ".env").exists() and not (self._root / "ui-state.json").exists():
            self._ui_state["setup_done"] = True
        self._running_gui = False
        self._pending_restart = False
        self._restart_pending = False
        self._stop_requested = False
        self._startup_revision = self._active_revision = 0
        self._runtime = RuntimeState()
        self._active_values = {}
        self._confirmed_context_text = ""
        self._pending_live_saves = {}
        self._seen_live_revisions = {}
        self.resize(min(self._ui_state["width"], available.width() - 24), min(self._ui_state["height"], available.height() - 48))
        values, prompt, self._startup_load_errors = load_settings_with_errors(self._root)
        self._recovery_sections = {
            index for index, name in ((0, ".env"), (1, "prompt.txt"))
            if any(name in error for error in self._startup_load_errors)
        }
        if all(values.get(key, "").strip() for key in ("TWITCH_CHANNEL", "TWITCH_BOT_NAME", "TWITCH_CLIENT_ID", "AI_API_KEY", "AI_MODEL", "AI_BASE_URL")):
            self._ui_state["setup_done"] = True
        self._has_saved_key = bool(values.get("AI_API_KEY"))
        self._dirty = False
        self._saving = False
        self._log_path = self._root / "bot-session.log"
        self._output = ProcessLines()
        self._output_scheduled = self._draining_output = self._runtime_dirty = False
        self._pipe_received = False
        self._pending_finish = None
        self._launch_failed = self._closing = False

        self.process = QProcess(self)
        self.process.started.connect(self._on_started)
        self.process.finished.connect(self._on_finished)
        self.process.errorOccurred.connect(self._on_process_error)
        # One ordered pipe and one decoder, including native stderr writes.
        self.process.setProcessChannelMode(QProcess.MergedChannels)
        self.process.readyReadStandardOutput.connect(self._on_stdout_ready)
        self._kill_timer = QTimer(self)
        self._kill_timer.setSingleShot(True)
        self._kill_timer.timeout.connect(self._kill_if_running)

        body = QWidget()
        body.setObjectName("workspace")
        outer_shell = QVBoxLayout(body)
        outer_shell.setContentsMargins(0, 0, 0, 0)
        outer_shell.setSpacing(0)
        workspace_row = QWidget()
        shell = QHBoxLayout(workspace_row)
        shell.setContentsMargins(0, 0, 0, 0)
        shell.setSpacing(0)
        self.sidebar = SlidingSidebar(74)
        side_contents = NavigationSurface()
        self.navigation_surface = side_contents
        panel_layout = QVBoxLayout(self.sidebar.panel)
        panel_layout.setContentsMargins(0, 0, 0, 0)
        self._side_scroll = scroll_page(side_contents, ambient=False)
        self._side_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        panel_layout.addWidget(self._side_scroll)
        side = QVBoxLayout(side_contents)
        self._side_layout = side
        side.setContentsMargins(8, 20, 8, 16)
        side.setSpacing(6)
        mark = QFrame()
        mark.setObjectName("brandMark")
        mark.setFixedSize(38, 38)
        mark_layout = QVBoxLayout(mark)
        mark_layout.setContentsMargins(1, 1, 1, 1)
        glyph = QLabel()
        glyph.setFixedSize(36, 36)
        glyph.setAlignment(Qt.AlignCenter)
        glyph.setPixmap(QIcon(str(resource_path("assets/app.ico"))).pixmap(36, 36))
        glyph.setAccessibleName("Twitch AI Bot")
        mark_layout.addWidget(glyph)
        self.nav_group = QButtonGroup(self)
        self.nav_buttons = []
        self._sidebar_aux = []
        nav_icons = ("sliders", "sparkles", "users", "messages", "shield", "activity", "flask", "book", "history", "sparkles")
        self._nav_icons = nav_icons
        for index, (name, _) in enumerate(PAGES):
            button = QPushButton()
            button.setProperty("variant", "nav")
            button.setProperty("sharedNavPill", True)
            button.setIcon(studio_icon(nav_icons[index]))
            button.setIconSize(QSize(18, 18))
            button.setCheckable(True)
            self.nav_group.addButton(button, index)
            self.nav_buttons.append(button)
            button.setToolTip(name)
            button.setAccessibleName(name)
        for heading, indices in (("РАБОТА", (5, 8)), ("НАСТРОЙКА БОТА", (1, 2, 3, 7)), ("ИНСТРУМЕНТЫ", (6, 4, 0))):
            group_label = label(heading, "eyebrow")
            self._sidebar_aux.append(group_label)
            group_label.setContentsMargins(16, 6, 0, 0)
            side.addWidget(group_label)
            group_label.hide()
            for index in indices:
                side.addWidget(self.nav_buttons[index])
        self.nav_buttons[9].hide()
        self.nav_group.idClicked.connect(self._navigate)
        side.addStretch()
        self.status = label("Остановлен", "historyStatus")
        self.status.setObjectName("status")
        self.status.setProperty("state", "idle")
        self.status.setWordWrap(False)
        folder = QPushButton("Папка с данными")
        folder.setAccessibleName("Открыть папку с данными")
        folder.setToolTip(folder.accessibleName())
        folder.setProperty("variant", "quiet")
        folder.setIcon(studio_icon("folder", size=16))
        folder.clicked.connect(self._open_folder)
        self._folder_button = folder
        side.addWidget(folder)
        version = label(f"v{VERSION}", "eyebrow")
        version.setAlignment(Qt.AlignCenter)
        side.addWidget(version)
        shell.addWidget(self.sidebar)

        main_area = QWidget()
        main_area.setObjectName("mainArea")
        main = QVBoxLayout(main_area)
        main.setContentsMargins(0, 0, 0, 0)
        main.setSpacing(0)
        topbar = QFrame()
        self.topbar = topbar
        topbar.setObjectName("topbar")
        header = QHBoxLayout(topbar)
        header.setContentsMargins(12, 8, 20, 8)
        header.setSpacing(10)
        self.menu_button = QPushButton()
        self.menu_button.setIcon(menu_icon())
        self.menu_button.setIconSize(QSize(22, 22))
        self.menu_button.setObjectName("menuToggle")
        self.menu_button.setFixedSize(40, 40)
        self.menu_button.setCheckable(True)
        self.menu_button.clicked.connect(self._toggle_sidebar)
        header.addWidget(self.menu_button)
        header.addWidget(mark)
        wordmark = QHBoxLayout()
        wordmark.setSpacing(7)
        self.brand_label = label(app_title(), "brand")
        wordmark.addWidget(self.brand_label)
        header.addLayout(wordmark)
        header.addStretch(1)
        self.workspace_channel = label("Ваш канал", "channel")
        header.addWidget(self.workspace_channel, 0, Qt.AlignVCenter)
        self.status.setMaximumWidth(190)
        header.addWidget(self.status, 0, Qt.AlignVCenter)
        self.start_button = QPushButton("Запустить бота")
        self.start_button.setObjectName("primary")
        self.start_button.setIcon(studio_icon("play", "#112B48", 16))
        self.start_button.clicked.connect(self._start)
        header.addWidget(self.start_button)
        self.restart_button = QPushButton("Перезапустить")
        self.restart_button.setAccessibleName("Сохранить изменения и перезапустить бота")
        self.restart_button.setToolTip("Сохранить изменения и перезапустить бота")
        self.restart_button.clicked.connect(self._restart)
        self.restart_button.hide()
        header.addWidget(self.restart_button)
        self.stop_button = QPushButton("Остановить бота")
        self.stop_button.setProperty("variant", "primary")
        self.stop_button.setIcon(studio_icon("stop", "#112B48", 16))
        self.stop_button.clicked.connect(self._stop)
        self.stop_button.hide()
        header.addWidget(self.stop_button)
        outer_shell.addWidget(topbar)
        content = QWidget()
        content_layout = QVBoxLayout(content)
        self._content_layout = content_layout
        self.page_title = label("", "title")
        self.page_description = label("", "muted", True)
        self.orbit_header = OrbitHeader(self.page_title, self.page_description)
        content_layout.addWidget(self.orbit_header)
        self.notice = label("", "error", True)
        self.notice.hide()
        content_layout.addWidget(self.notice)
        self.pages = QStackedWidget()
        self.pages.addWidget(self._build_connection(values))
        self.pages.addWidget(self._build_behavior(prompt))
        self.profiles_editor = ProfilesEditor(self._root / "profiles.json")
        self.profiles_editor.retry.clicked.connect(self._profiles_reloaded)
        self.profiles_editor.test_requested.connect(self._test_profile)
        self.pages.addWidget(self.profiles_editor)
        self.autonomous_page = AutonomousPage(self._root)
        self.pages.addWidget(self.autonomous_page)
        self.safety_page = SafetyPage(self._root, self._test_credentials, self._runtime_model)
        self.pages.addWidget(self.safety_page)
        self.pages.addWidget(self._build_activity())
        self.testing_page = TestingPage(self._test_credentials, self._test_snapshot,
                                        lambda: self.profiles_editor.rows, safety_store=self.safety_page.store,
                                        get_answer_model=lambda: self.model.currentText(), get_diagnostic_model=self._runtime_model)
        self.pages.addWidget(self.testing_page)
        self.local_context_page = LocalContextPage(
            self._root, get_credentials=self._test_credentials, get_default_model=self._runtime_model
        )
        self.pages.addWidget(self.local_context_page)
        self.history_page = HistoryPage(self._root)
        self.pages.addWidget(self.history_page)
        self.pages.addWidget(self._build_setup())
        self._detail_views = {"profiles": self.profiles_editor.master_detail,
                              "context": self.local_context_page.master_detail,
                              "history": self.history_page.master_detail}
        for name, sizes in self._ui_state["splitters"].items():
            self._detail_views[name].restore_sizes(sizes)
        self.safety_page.test_requested.connect(self._test_security)
        self.safety_page.policy_changed.connect(self.testing_page.diagnostic.update_policy)
        self.safety_page.history_requested.connect(self._security_history)
        content_layout.addWidget(self.pages, 1)
        main.addWidget(content, 1)

        footer = QFrame()
        self.footer = footer
        footer.setObjectName("footer")
        actions = QHBoxLayout(footer)
        actions.setContentsMargins(20, 6, 20, 6)
        actions.setSpacing(8)
        self.save_hint = label("Все изменения сохранены", "muted", True)
        actions.addWidget(self.save_hint, 1)
        self.revert_button = QPushButton("Отменить изменения")
        self.revert_button.clicked.connect(lambda: self._revert_section(self.pages.currentIndex()))
        actions.addWidget(self.revert_button)
        self.section_save_button = QPushButton("Сохранить")
        self.section_save_button.setProperty("variant", "primary")
        self.section_save_button.clicked.connect(lambda: self._save_section(self.pages.currentIndex()))
        actions.addWidget(self.section_save_button)
        self.save_button = QPushButton("Сохранить всё")
        self.save_button.setIcon(studio_icon("save", "#F3F5FA", 16))
        self.save_button.setToolTip("Сохранить все разделы · Ctrl+S")
        self.save_button.clicked.connect(lambda: self._save_all())
        actions.addWidget(self.save_button)
        main.addWidget(footer)
        self.settings_tabs.currentChanged.connect(self._update_changes)
        self.pages.currentChanged.connect(self._update_changes)
        shell.addWidget(main_area, 1)
        outer_shell.addWidget(workspace_row, 1)
        self.setCentralWidget(body)
        focus_order = [self.nav_buttons[index] for index in (5, 8, 1, 2, 3, 7, 6, 4, 0)]
        focus_order += [self._folder_button, self.menu_button, self.start_button, self.stop_button]
        for first, second in zip(focus_order, focus_order[1:]):
            QWidget.setTabOrder(first, second)
        self._set_sidebar(self._sidebar_expanded, animate=False)
        self._navigate(PAGE_CONNECTION)
        for widget in (self.channel, self.bot_name, self.client_id, self.reward_title,
                       self.base_url, self.api_key, self.fallback_models):
            widget.textChanged.connect(self._mark_dirty)
        self.model.currentTextChanged.connect(self._mark_dirty)
        self.prompt.textChanged.connect(self.prompt_builder.prompt_changed)
        self.prompt.textChanged.connect(self._mark_dirty)
        self.prompt.textChanged.connect(self._update_prompt_count)
        self.profiles_editor.changed.connect(self._mark_dirty)
        self.profiles_editor.changed.connect(self.testing_page.refresh_profiles)
        self.api_key.textChanged.connect(self.testing_page.invalidate_catalog)
        self.base_url.textChanged.connect(self.testing_page.invalidate_catalog)
        self.api_key.textChanged.connect(self.model_catalog.invalidate)
        self.base_url.textChanged.connect(self.model_catalog.invalidate)
        self.api_key.textChanged.connect(self.prompt_builder.model_catalog.invalidate)
        self.base_url.textChanged.connect(self.prompt_builder.model_catalog.invalidate)
        self.prompt_builder.test_requested.connect(self._test_prompt_draft)
        self.prompt_builder.connection_requested.connect(lambda: self._navigate(PAGE_CONNECTION))
        self.local_context_page.changed.connect(self._local_context_changed)
        self.api_key.textChanged.connect(self.local_context_page.invalidate_catalog)
        self.base_url.textChanged.connect(self.local_context_page.invalidate_catalog)
        self.safety_page.changed.connect(self._local_context_changed)
        self.api_key.textChanged.connect(self.safety_page.model_catalog.invalidate)
        self.base_url.textChanged.connect(self.safety_page.model_catalog.invalidate)
        self.model.currentTextChanged.connect(self.safety_page._changed)
        self.autonomous_page.enabled.toggled.connect(self._refresh_workspace)
        self.autonomous_page.mode.currentIndexChanged.connect(self._refresh_workspace)
        self.autonomous_page.apply_button.clicked.connect(self._refresh_workspace)
        self.autonomous_page.reset_button.clicked.connect(self._refresh_workspace)
        QShortcut(QKeySequence.Save, self, activated=lambda: self._save_all())
        self._saved_values = dict(values)
        self._saved_fields = self._fields()
        self._saved_prompt = prompt
        self._saved_profiles = deepcopy(self.profiles_editor.rows)
        self.autonomous_page.changed.connect(self._update_changes)
        self.safety_page.changed.connect(self._update_changes)
        self.local_context_page.changed.connect(self._update_changes)
        self.autonomous_page.apply_button.hide()
        self.safety_page.apply_button.hide()
        self.local_context_page.apply_button.hide()
        self.local_context_page.hint.hide()
        self.dashboard.setup_card.setVisible(not self._ui_state["setup_done"])
        QApplication.instance().setProperty("animations", self._ui_state["animations"])
        apply_theme(QApplication.instance(), self._ui_state["theme"])
        self._navigate(PAGE_SETUP if not (self._root / ".env").exists() and not self._ui_state["setup_done"] else PAGE_ACTIVITY)
        if self._startup_load_errors:
            self.notice.setText(" ".join(self._startup_load_errors))
            self.notice.show()
        self._refresh_icons()
        self._update_changes()
        self._update_prompt_count()
        self._refresh_workspace()
        if upgrade_generated_prompt(prompt) != prompt:
            self._mark_dirty()
            self.save_hint.setText(f"Служебный лимит обновлён до {ANSWER_MAX_CHARS} символов — нажмите «Сохранить»")

    def _toggle_sidebar(self, expanded):
        if self.width() >= 1180:
            self._show_nav_labels = expanded
            self._set_sidebar(True, animate=False)
        else:
            self._set_sidebar(expanded)

    def _set_sidebar(self, expanded, animate=True):
        self._sidebar_expanded = expanded
        wide = self.width() >= 1180
        labels = wide and self._show_nav_labels
        short_rail = not labels and self.height() < 600
        self.menu_button.setChecked(labels if wide else expanded)
        caption = ("Свернуть меню" if labels else "Развернуть меню") if wide else ("Скрыть меню" if expanded else "Показать меню")
        for button in self.nav_buttons:
            button.setText(button.accessibleName() if labels else "")
            if labels:
                button.setMinimumHeight(0)
                button.setMaximumHeight(16777215)
            else:
                button.setFixedHeight(32 if short_rail else 38)
        for heading in self._sidebar_aux:
            heading.setVisible(labels)
        self._folder_button.setText("Папка с данными" if labels else "")
        if labels:
            self._folder_button.setMinimumHeight(0)
            self._folder_button.setMaximumHeight(16777215)
            self.nav_buttons[PAGE_AUTONOMOUS].setMinimumHeight(54)
        else:
            self._folder_button.setFixedHeight(32 if short_rail else 38)
        self._side_layout.setContentsMargins(8, 6 if short_rail else 12, 8, 6 if short_rail else 10)
        self._side_layout.setSpacing(2 if short_rail else 4 if not labels else 6)
        self.sidebar.panel_width = 206 if labels else 74
        self.sidebar.panel.setFixedWidth(self.sidebar.panel_width)
        self.menu_button.setToolTip(caption)
        self.menu_button.setAccessibleName(caption)
        self.setMinimumSize(self._expanded_minimum if expanded else self._collapsed_minimum)
        self.sidebar.set_expanded(expanded)

    def _navigate(self, index):
        if index == PAGE_TESTING:
            self.testing_page.refresh_profiles()
        self.pages.setCurrentIndex(index)
        self.nav_buttons[index].setChecked(True)
        self.navigation_surface.select(self.nav_buttons[index])
        self.orbit_header.set_page(PAGES[index][0], index == PAGE_ACTIVITY, PAGES[index][1])
        self._refresh_workspace()

    def _test_credentials(self):
        saved_key = saved_provider_key(read_config(self._root / '.env'), self.base_url.text()) if not self.api_key.text().strip() else ''
        return credentials(self.base_url.text(), self.api_key.text(), saved_key)

    def _runtime_model(self):
        return self._active_values.get("AI_MODEL", self.model.currentText()) if self._running_gui else self.model.currentText()

    def _test_snapshot(self, models, question, sender, login, profile_index, *, prompt_override=None,
                       recent_context="", use_knowledge=True):
        # Only the key may come from saved settings. All drafts come from widgets.
        auth = self._test_credentials()
        if self.profiles_editor.load_error:
            raise ValueError(self.profiles_editor.load_error)
        profile = None
        if sender == "profile":
            if profile_index is not None and 0 <= profile_index < len(self.profiles_editor.rows):
                profile = deepcopy(self.profiles_editor.rows[profile_index])
        prompt = self.prompt.toPlainText() if prompt_override is None else prompt_override
        knowledge = None
        if use_knowledge:
            try:
                knowledge = validate_document(self.local_context_page.raw_document())
            except ValueError as exc:
                raise ValueError(f"Проверьте черновик в «Знаниях канала». {exc}") from None
        with policy_scope(self.safety_page.store):
            return make_snapshot(auth, models, question, prompt, sender,
                                 login, profile, read_test_memory(self._root),
                                 profiles=deepcopy(self.profiles_editor.rows),
                                 local_context=knowledge, recent_context=recent_context)

    def _test_security(self):
        self.testing_page.open_diagnostic()
        self._navigate(PAGE_TESTING)

    def _security_history(self, scenario, record_id=''):
        kind = 'reward' if scenario == 'reward' else 'autonomous' if scenario in ('autonomous', 'preview') else ''
        self.history_page.kind.setCurrentIndex(self.history_page.kind.findData(kind))
        self.history_page.status.setCurrentIndex(self.history_page.status.findData('preview' if scenario == 'preview' and not record_id else ''))
        self.history_page.session_filter.setCurrentIndex(0)
        self.history_page.search.setText('id:' + record_id if record_id else '')
        self.history_page.refresh(reset=True)
        self._navigate(PAGE_HISTORY)

    def _test_prompt(self):
        self.testing_page.open_for_prompt()
        self._navigate(PAGE_TESTING)

    def _test_prompt_draft(self, prompt):
        self.testing_page.open_for_prompt(prompt)
        self._navigate(PAGE_TESTING)

    def _test_profile(self, index):
        self.testing_page.open_for_profile(index)
        self._navigate(PAGE_TESTING)

    def _open_folder(self):
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(self._root)))

    def _build_connection(self, values):
        page = QWidget()
        grid = QGridLayout(page)
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setHorizontalSpacing(20)
        grid.setColumnStretch(0, 1)
        grid.setColumnStretch(1, 1)
        twitch, twitch_layout = card("Twitch", "Канал, аккаунт бота и награда")
        self.channel = QLineEdit(values.get("TWITCH_CHANNEL", ""))
        self.channel.setPlaceholderText("@channel или ссылка")
        self.bot_name = QLineEdit(values.get("TWITCH_BOT_NAME", ""))
        self.bot_name.setPlaceholderText("Логин аккаунта бота")
        self.client_id = QLineEdit(values.get("TWITCH_CLIENT_ID", ""))
        self.client_id.setPlaceholderText("Client ID приложения Public")
        self.reward_title = QLineEdit(values.get("TWITCH_REWARD_TITLE", "Вопрос ИИ"))
        for caption, widget in (("Канал", self.channel), ("Аккаунт бота", self.bot_name),
                                ("Client ID", self.client_id), ("Название награды", self.reward_title)):
            twitch_layout.addWidget(field(caption, widget))
        twitch_layout.addWidget(label("В награде Twitch включите обязательный ввод текста.", "muted", True))
        twitch_layout.addStretch()
        docs = StudioLinkLabel()
        docs.setText('<a href="https://dev.twitch.tv/console/apps">Создать приложение в Twitch ↗</a>')
        docs.setOpenExternalLinks(True)
        docs.setWordWrap(True)
        twitch_layout.addWidget(docs)

        ai, ai_layout = card("Нейросеть", "API, совместимый с Chat Completions")
        self.base_url = QLineEdit(values.get("AI_BASE_URL", "https://ai.starimg.ru/v1"))
        self.api_key = QLineEdit()
        self.api_key.setEchoMode(QLineEdit.Password)
        self.api_key.setPlaceholderText("Ключ сохранён" if self._has_saved_key else "Ключ вашего AI-сервиса")
        self.model_catalog = ModelCatalogControl(values.get("AI_MODEL", AI_FALLBACK_MODELS[0]), self._test_credentials)
        self.model = self.model_catalog.combo
        self.fallback_models = FallbackModelControl(values.get("AI_FALLBACK_MODELS", ""))
        self.model_catalog.models_changed.connect(self.fallback_models.replace_models)
        for caption, widget in (("Base URL", self.base_url), ("API-ключ", self.api_key),
                                ("Основная модель", self.model_catalog), ("Запасные модели · необязательно", self.fallback_models)):
            if widget is self.fallback_models:
                self.fallback_disclosure = Disclosure("Запасные модели · необязательно", widget)
                ai_layout.addWidget(self.fallback_disclosure)
            else:
                ai_layout.addWidget(field(caption, widget))
        self.fallback_models.setToolTip("Запасные модели вызываются по порядку при сбоях основной. Выберите их галочками или добавьте свой ID.")
        ai_layout.addStretch()
        ai_layout.addWidget(label("Ключ хранится только на этом компьютере.", "muted", True))
        grid.addWidget(ResponsiveColumns(ai, twitch), 0, 0, 1, 2)
        grid.setRowStretch(1, 1)
        return self._settings_tabs(scroll_page(page))

    def _build_behavior(self, prompt):
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(20)
        main, main_layout = card("Общий промпт", f"Эти инструкции действуют для всех зрителей. Обычные ответы — до {ANSWER_MAX_CHARS} символов. Можно оставить пустым.")
        self.prompt = ScrollPlainTextEdit(upgrade_generated_prompt(prompt))
        self.prompt.setAccessibleName("Общий системный промпт")
        self.prompt.setPlaceholderText(f"Опишите характер бота, язык и стиль ответов.\n\nНапример: отвечай по-русски, дружелюбно и кратко. Укладывайся в {ANSWER_MAX_CHARS} символов. Не используй Markdown.")
        self.prompt.setMinimumHeight(240)
        main_layout.addWidget(self.prompt, 1)
        row = QHBoxLayout()
        self.prompt_count = label("", "muted")
        row.addWidget(self.prompt_count)
        row.addStretch()
        self.test_prompt_button = QPushButton("Проверить ответ")
        self.test_prompt_button.clicked.connect(self._test_prompt)
        row.addWidget(self.test_prompt_button)
        self.reset_prompt = QPushButton("Очистить")
        self.reset_prompt.setProperty("variant", "quiet")
        self.reset_prompt.clicked.connect(self.prompt.clear)
        row.addWidget(self.reset_prompt)
        main_layout.addLayout(row)
        self.behavior_mode = NoWheelComboBox()
        self.behavior_mode.addItems(("Редактировать", "Создать", "Улучшить"))
        self.behavior_mode.setAccessibleName("Работа с характером бота")
        layout.addWidget(SegmentedControl(self.behavior_mode))
        self.prompt.setMinimumHeight(320)
        self.prompt_builder = PromptBuilder(self._test_credentials, self.prompt.toPlainText,
                                            self.prompt.setPlainText)
        self.behavior_pages = QStackedWidget()
        self.behavior_pages.addWidget(scroll_page(main))
        self.behavior_pages.addWidget(scroll_page(self.prompt_builder))
        layout.addWidget(self.behavior_pages, 1)
        def mode_changed(index):
            self.prompt_builder.set_operation_mode("improve" if index == 2 else "create")
            self.behavior_pages.setCurrentIndex(0 if index == 0 else 1)
        self.behavior_mode.currentIndexChanged.connect(mode_changed)
        return page

    def _build_activity(self):
        self.dashboard = Dashboard(self._root)
        self.dashboard.history_requested.connect(lambda: self._navigate(PAGE_HISTORY))
        self.dashboard.settings_requested.connect(lambda: self._navigate(PAGE_CONNECTION))
        self.dashboard.test_requested.connect(self._test_prompt)
        self.dashboard.setup_requested.connect(self._open_setup)
        self.dashboard.autonomy_requested.connect(lambda: self._navigate(PAGE_AUTONOMOUS))
        self.dashboard.autonomy_mode_changed.connect(self._dashboard_autonomy_mode)
        self.questions_label = self.dashboard.metrics["questions"]
        self.answers_label = self.dashboard.metrics["answers"]
        self.auth_hint = self.dashboard.auth_hint
        self.log = self.dashboard.log
        self.inspector_values = self.dashboard.inspector_values
        self.connection_pill = self.dashboard.connection_pill
        return self.dashboard

    def _refresh_workspace(self, *_):
        """Display drafts and saved live settings without changing their persistence."""
        source = self._active_values if self._running_gui else getattr(self, "_saved_values", self._fields())
        channel = source.get("TWITCH_CHANNEL", "").strip()
        try:
            channel = normalize("TWITCH_CHANNEL", channel) if channel else ""
        except ValueError:
            channel = ""
        channel_caption = f"@{channel}" if channel else "Канал не выбран"
        limit = 190 if self.width() >= 1100 else 132
        self.workspace_channel.setText(self.workspace_channel.fontMetrics().elidedText(channel_caption, Qt.ElideRight, limit))
        self.workspace_channel.setToolTip(channel_caption)
        self.inspector_values["channel"].setText(channel_caption)
        self.inspector_values["model"].setText(source.get("AI_MODEL", "").strip() or "Не выбрана")
        self.inspector_values["reward"].setText(source.get("TWITCH_REWARD_TITLE", "").strip() or "Не указана")
        auto = self.autonomous_page.saved
        if self._running_gui:
            if self._runtime.auto_known:
                confirmed_auto = (
                    ("Предпросмотр" if self._runtime.auto_mode == "preview" else "Публикация в чат")
                    if self._runtime.auto_enabled else "Выключены"
                )
                worker_auto_ver = self._runtime.settings.get("autonomous")
                saved_differs = (
                    auto.enabled != self._runtime.auto_enabled
                    or (auto.enabled and auto.mode != self._runtime.auto_mode)
                )
                pending_auto = saved_differs or (
                    worker_auto_ver is not None and worker_auto_ver != revision_id(self.autonomous_page.revision)
                )
                if worker_auto_ver in (revision_id("invalid"), revision_id("unavailable")):
                    auto_text = f"{confirmed_auto} · ошибка применения"
                elif pending_auto:
                    auto_text = f"{confirmed_auto} · ожидается применение"
                else:
                    auto_text = confirmed_auto
            else:
                auto_text = "Ожидает подтверждения"
        else:
            auto_text = ("Предпросмотр" if auto.mode == "preview" else "Публикация в чат") if auto.enabled else "Выключены"
        self.dashboard.update_participation(auto, active_text=auto_text if self._running_gui else None)
        self.inspector_values["autonomous"].setText(auto_text)
        context = self.local_context_page.saved
        active_cards = sum(entry.enabled for entry in context.cards)
        saved_ctx_text = f"Включён · активных карточек: {active_cards}" if context.settings.enabled else "Выключен"
        if self._running_gui:
            worker_ctx_ver = self._runtime.settings.get("context")
            expected_ctx_ver = revision_id(context.revision)
            if worker_ctx_ver in (revision_id("invalid"), revision_id("unavailable")):
                ctx_text = "Ошибка применения"
            elif worker_ctx_ver == expected_ctx_ver:
                self._confirmed_context_text = saved_ctx_text
                ctx_text = saved_ctx_text
            elif self._confirmed_context_text:
                ctx_text = f"{self._confirmed_context_text} · ожидается применение"
            else:
                ctx_text = "Ожидает подтверждения"
        else:
            ctx_text = saved_ctx_text
        self.inspector_values["context"].setText(ctx_text)
        self.connection_pill.setText(self.status.text())
        configured = all(source.get(key, "").strip() for key in ("TWITCH_CHANNEL", "TWITCH_BOT_NAME", "TWITCH_CLIENT_ID", "AI_API_KEY", "AI_MODEL", "AI_BASE_URL"))
        self.dashboard.setup_card.setVisible(not configured)
        self.dashboard.update_state(self._runtime)
        session = self._runtime.session if self._running_gui else ""
        for page in (self.dashboard, self.history_page, self.safety_page):
            page.session_refresh.set_session(session)
        self.orbit_header.update_state(self._runtime)
        self.dashboard.inspector_title.setText("Используется ботом" if self._running_gui else "Сохранённые настройки")

    def _set_status(self, text, state):
        if self.status.text() != text:
            self.status.setText(text)
        if self.status.property("state") != state:
            self.status.setProperty("state", state)
            self.status.style().unpolish(self.status)
            self.status.style().polish(self.status)
        self.connection_pill.setText(text)

    def _update_prompt_count(self):
        self.prompt_count.setText(f"{len(self.prompt.toPlainText()):,} / 20 000 символов".replace(",", " "))

    def _mark_dirty(self, *_):
        if self._saving:
            return
        self.notice.hide()
        self._update_changes()
        self._refresh_workspace()

    def _local_context_changed(self):
        self._update_changes()
        self._refresh_workspace()

    def _validate_startup(self, *, for_start=False, only=None):
        if for_start:
            _values, _prompt, errors = load_settings_with_errors(self._root)
            if errors:
                raise ValueError(" ".join(errors) + " Перед запуском исправьте файл вручную или явно сохраните соответствующий раздел; исходный файл будет сохранён в резервной копии.")
            if self._recovery_sections:
                raise ValueError("Настройки восстановлены на диске. Откройте приложение заново, чтобы загрузить их перед запуском.")
        if only in (None, PAGE_VIEWERS):
            try:
                self.profiles_editor.validated()
            except ProfileError:
                self._navigate(PAGE_VIEWERS)
                raise
        if only in (None, PAGE_CONNECTION) or for_start:
            fields = self._fields() if only in (None, PAGE_CONNECTION) else self._saved_values
            try:
                previous = read_config(self._root / ".env")
            except UnicodeError:
                if for_start:
                    raise ValueError("Файл .env не читается. Исправьте его или сохраните настройки подключения заново.")
                previous = {}
            for name, _ in FIELDS:
                value = fields[name]
                if name == "AI_API_KEY" and not value.strip():
                    value = saved_provider_key(previous, fields['AI_BASE_URL'])
                    if previous.get(name) and not value:
                        self._navigate(PAGE_CONNECTION)
                        self.settings_tabs.setCurrentIndex(0)
                        message = 'Адрес провайдера изменился. Введите API-ключ для нового адреса.'
                        field_error(self.api_key, message)
                        raise ValueError(message)
                if for_start or value.strip():
                    try:
                        normalize(name, value)
                    except ValueError as exc:
                        self._navigate(PAGE_CONNECTION)
                        self.settings_tabs.setCurrentIndex(0)
                        field_error(self._field_widgets()[name], str(exc))
                        raise
        text = self.prompt.toPlainText() if only in (None, PAGE_BEHAVIOR) else self._saved_prompt
        if only in (None, PAGE_BEHAVIOR) and len(text.strip()) > 20000:
            self._navigate(PAGE_BEHAVIOR)
            field_error(self.prompt, "Общий промпт должен содержать не более 20 000 символов.")
            raise ValueError("Общий промпт должен содержать не более 20 000 символов.")

    def _profiles_reloaded(self):
        if not self.profiles_editor.load_error:
            self._file_versions[2] = self._file_version("profiles.json")
            self._saved_profiles = deepcopy(self.profiles_editor.rows)
            self._update_changes()

    def _file_version(self, name):
        try:
            info = (self._root / name).stat()
        except FileNotFoundError:
            return None
        except OSError:
            return "unreadable"
        return info.st_mtime_ns, info.st_size, info.st_ino

    def _save(self, *, for_start=False, only=None, pair=False):
        self.notice.hide()
        self._saving = True
        try:
            self._validate_startup(for_start=for_start, only=only)
            changed = self._changed_sections()
            write = set()
            for index, name in enumerate(self._startup_files):
                if only not in (None, index) or (pair and index == 2):
                    continue
                version = self._file_version(name)
                if version != self._file_versions[index]:
                    # Explicit recovery of invalid UTF-8 keeps the original bytes.
                    recovering = (not for_start and index in (0, 1)
                                  and any(name in msg for msg in load_settings_with_errors(self._root)[2]))
                    if not recovering:
                        raise ValueError(f"Файл {name} изменён в другом окне или программе. Скопируйте черновик и откройте приложение заново.")
                if not for_start or index in changed or version is None:
                    write.add(index)
            fields = self._fields() if only in (None, PAGE_CONNECTION) else self._saved_values
            prompt = upgrade_generated_prompt((self.prompt.toPlainText() if only in (None, PAGE_BEHAVIOR) else self._saved_prompt).strip())
            sections = tuple(name for index, name in ((0, "connection"), (1, "behavior")) if index in write)
            if sections:
                save_settings(fields, prompt, self._root, allow_incomplete=not for_start,
                              sections=sections, invalidate_auth=not self._running_gui,
                              recover_unreadable=not for_start)
            if PAGE_CONNECTION in write:
                self._file_versions[0] = self._file_version(".env")
                self._recovery_sections.discard(0)
                self._saved_values = load_settings_with_errors(self._root)[0]
                self._has_saved_key = bool(self._saved_values.get("AI_API_KEY"))
                self.api_key.clear()
                self.api_key.setPlaceholderText("Ключ сохранён" if self._has_saved_key else "Ключ вашего AI-сервиса")
                self._saved_fields = self._fields()
                if 0 in changed:
                    self._startup_revision += 1
            if PAGE_BEHAVIOR in write:
                self._file_versions[1] = self._file_version("prompt.txt")
                self._recovery_sections.discard(1)
                if self.prompt.toPlainText() != prompt:
                    self.prompt.setPlainText(prompt)
                self._saved_prompt = prompt
                if 1 in changed:
                    self._startup_revision += 1
            if PAGE_VIEWERS in write:
                rows = self.profiles_editor.validated()
                save_profiles(self._root / "profiles.json", rows)
                self._file_versions[2] = self._file_version("profiles.json")
                self.profiles_editor.saved(rows)
                self._saved_profiles = deepcopy(rows)
                if 2 in changed:
                    self._startup_revision += 1
            self._pending_restart = self._running_gui and self._startup_revision != self._active_revision
            return True
        except OSError:
            self.notice.setText("Не все разделы удалось сохранить. Черновики остаются в редакторах; проверьте доступ к папке с данными.")
            self.notice.show()
            return False
        except ValueError as exc:
            self.notice.setText(str(exc))
            self.notice.show()
            return False
        finally:
            self._saving = False
            self._pending_restart = self._running_gui and self._startup_revision != self._active_revision
            self._update_changes()
            self._refresh_workspace()

    def _field_widgets(self):
        return {"TWITCH_CHANNEL": self.channel, "TWITCH_BOT_NAME": self.bot_name,
                "TWITCH_CLIENT_ID": self.client_id, "TWITCH_REWARD_TITLE": self.reward_title,
                "AI_BASE_URL": self.base_url, "AI_API_KEY": self.api_key,
                "AI_MODEL": self.model, "AI_FALLBACK_MODELS": self.fallback_models}

    def _dashboard_autonomy_mode(self, choice):
        ok = self.autonomous_page.set_live_mode(choice)
        if ok:
            self.notice.hide()
        elif self.autonomous_page.error.text():
            self.notice.setText(self.autonomous_page.error.text())
            self.notice.show()
        self._update_changes()
        self._refresh_workspace()

    def _set_running(self, running):
        was_running = self._running_gui
        self._running_gui = running
        if not running:
            self._pending_restart = False
            self._confirmed_context_text = ""
            self._pending_live_saves.clear()
            self._seen_live_revisions.clear()
        elif not was_running:
            self._pending_live_saves.clear()
            self._seen_live_revisions = {
                "autonomous": revision_id(self.autonomous_page.revision),
                "safety": revision_id(self.safety_page.applied.version),
                "context": revision_id(self.local_context_page.saved.revision),
            }
        self.autonomous_page.set_running(running)
        self.local_context_page.set_running(running)
        self.prompt_builder.set_editable(True)
        self.model_catalog.set_editable(True)
        self.profiles_editor.set_editable(True)
        for widget in (*self._field_widgets().values(), self.prompt, self.reset_prompt):
            widget.setEnabled(True)
        self.start_button.setVisible(not running)
        self.start_button.setEnabled(not running)
        self.stop_button.setVisible(running)
        self.stop_button.setEnabled(running)
        self._update_changes()
        self._refresh_workspace()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if not hasattr(self, "nav_buttons"):
            return
        compact = event.size().width() < 1100
        short = event.size().height() < 760
        self._content_layout.setContentsMargins(8 if compact else 16, 4 if short else 12, 4, 8 if short else 12)
        self._content_layout.setSpacing(6 if short else 12)
        self.orbit_header.set_short(short)
        self.restart_button.setText("" if compact else "Перезапустить")
        self._set_sidebar(self.width() >= 1180 or self._sidebar_expanded, animate=False)
        if hasattr(self, "dashboard"):
            self._refresh_workspace()

    def _fields(self) -> dict[str, str]:
        return {
            "TWITCH_CHANNEL": self.channel.text(),
            "TWITCH_BOT_NAME": self.bot_name.text(),
            "TWITCH_CLIENT_ID": self.client_id.text(),
            "AI_BASE_URL": self.base_url.text(),
            "AI_API_KEY": self.api_key.text(),
            "AI_MODEL": self.model.currentText(),
            "AI_FALLBACK_MODELS": self.fallback_models.text(),
            "TWITCH_REWARD_TITLE": self.reward_title.text(),
        }

    def _start(self) -> None:
        if (self._closing or self._pending_finish is not None or
                self.process.state() != QProcess.NotRunning or not self._save_all(for_start=True)):
            return
        try:
            invalidate_tokens(self._root, self._active_values or self._saved_values, self._saved_values)
        except OSError:
            self.notice.setText("Не удалось обновить авторизацию для новых настроек. Проверьте доступ к папке с данными.")
            self.notice.show()
            return
        try:
            self._log_path.write_text("", encoding="utf-8")
        except OSError:
            self.notice.setText("Не удалось создать журнал работы. Проверьте доступ к папке с данными приложения и повторите запуск.")
            self.notice.show()
            return
        self._output = ProcessLines()
        self._pipe_received = self._launch_failed = False
        self._runtime_dirty = False
        self._runtime = RuntimeState()
        self._stop_requested = False
        self._active_values = dict(self._saved_values)
        self._active_revision = self._startup_revision
        self._pending_restart = False
        self.auth_hint.reset()
        self._navigate(PAGE_ACTIVITY)
        self.autonomous_page.clear_events()
        self.questions_label.setText("0")
        self.answers_label.setText("0")
        self.log.clear()
        self.log.appendPlainText(f"Запускаю {app_title()}…")
        self._set_status("Запускается…", "starting")
        self._set_running(True)
        self.process.setWorkingDirectory(str(self._root))
        if getattr(sys, "frozen", False):
            self.process.start(sys.executable, ["--bot", str(self._log_path), "--pipe"])
        else:
            self.process.start(sys.executable, ["-u", str(resource_path("app.py")), "--bot", str(self._log_path), "--pipe"])

    def _stop(self) -> None:
        if self.process.state() == QProcess.NotRunning:
            return
        self._stop_requested = True
        self.auth_hint.reset()
        self._set_status("Останавливается…", "stopping")
        self.stop_button.setEnabled(False)
        try:
            self.process.write(b"STOP\n")
            self.process.closeWriteChannel()
        except RuntimeError:
            pass
        if sys.platform != "win32":
            self.process.terminate()
        self._kill_timer.start(3000)

    def _kill_if_running(self) -> None:
        if self.process.state() != QProcess.NotRunning:
            self.process.kill()

    def _on_started(self) -> None:
        self._set_status("Подключается…", "starting")

    def _on_finished(self, exit_code: int, _status: QProcess.ExitStatus) -> None:
        self._kill_timer.stop()
        self._on_stdout_ready()
        if not self._pipe_received:
            # Startup diagnostics only, if the worker could not open its pipe.
            # Never poll or replay the archive alongside the live byte stream.
            try:
                self._output.feed(self._log_path.read_bytes())
            except OSError:
                pass
        self._output.feed(b"", final=True)
        self._pending_finish = exit_code, _status
        self._drain_output()

    def _finish_process(self, exit_code, exit_status):
        self.log.appendPlainText(f"Бот остановлен (код {exit_code}).")
        self._runtime.chat = self._runtime.eventsub = "disconnected"
        self._runtime.queue = 0
        self._runtime.processing = False
        auth = self._runtime.auth
        expected_stop = self._stop_requested
        failed = not expected_stop and (exit_code != 0 or exit_status == QProcess.ExitStatus.CrashExit)
        self._runtime.process = "error" if failed else "idle"
        auth_failed = failed and auth.get("state") in ("required", "failed")
        if auth_failed:
            self.auth_hint.show_error(auth.get("reason"))
        else:
            self.auth_hint.reset()
        self._runtime.auth = {}
        text = ("Не удалось запустить" if self._launch_failed else "Ошибка авторизации" if auth_failed else
                "Ошибка процесса" if failed else "Остановлен")
        self._set_status(text, "error" if failed else "idle")
        self._set_running(False)
        if self._restart_pending and not self._closing:
            self._restart_pending = False
            QTimer.singleShot(0, self, self._start)

    def _on_process_error(self, error: QProcess.ProcessError) -> None:
        self._on_stdout_ready()
        heading = "Ошибка запуска бота" if error == QProcess.FailedToStart else "Ошибка процесса"
        self.log.appendPlainText(f"{heading}: {self.process.errorString()}")
        if error == QProcess.FailedToStart:
            self._launch_failed = True
            self._on_finished(1, QProcess.NormalExit)

    def _on_stdout_ready(self):
        if not self.process.isOpen():
            return
        chunk = bytes(self.process.readAllStandardOutput())
        if chunk:
            self._pipe_received = True
            self._output.feed(chunk)
            self._schedule_output()

    def _consume(self, text: str) -> None:
        self._output.feed_text(text)
        self._schedule_output()

    def _schedule_output(self):
        if not self._output_scheduled and not self._closing:
            self._output_scheduled = True
            QTimer.singleShot(0, self, self._drain_output)

    def _drain_output(self):
        self._output_scheduled = False
        if self._closing or self._draining_output:
            return
        deadline = perf_counter() + .005
        self._draining_output = True
        try:
            for _ in range(100):
                if not self._output.lines:
                    break
                self._append_log(self._output.lines.popleft())
                if perf_counter() >= deadline:
                    break
        finally:
            self._draining_output = False
        if self._runtime_dirty:
            self._runtime_dirty = False
            self._render_runtime()
        if self._output.lines:
            self._schedule_output()
        elif self._pending_finish is not None:
            result, self._pending_finish = self._pending_finish, None
            self._finish_process(*result)

    def _append_log(self, line: str) -> None:
        if line.startswith(PREFIX):
            if self._runtime.consume(line):
                if self._draining_output:
                    self._runtime_dirty = True
                else:
                    self._render_runtime()
            return
        if line.startswith("AUTO_EVENT "):
            try:
                event = json.loads(line.removeprefix("AUTO_EVENT "))
                fields = ("time", "status", "action", "text", "reason", "target")
                if (isinstance(event, dict) and all(isinstance(event.get(key, ""), str) for key in fields)
                        and isinstance(event.get("basis", []), list)
                        and all(type(value) in (int, str) for value in event.get("basis", []))):
                    self.autonomous_page.push_event(event)
            except (ValueError, TypeError, RecursionError):
                pass
            return
        self.log.appendPlainText(line)

    def _render_runtime(self):
        state = self._runtime
        auth = state.auth
        if self._stop_requested:
            self._set_status("Останавливается…", "stopping")
        elif auth.get("state") == "required":
            self._set_status("Ожидает входа в Twitch", "starting")
        elif auth.get("state") == "failed":
            self._set_status("Ошибка авторизации", "error")
        elif state.chat == "ready" and state.eventsub == "ready":
            self._set_status("Бот работает", "running")
        elif state.chat in ("disconnected", "error") or state.eventsub in ("disconnected", "error"):
            self._set_status("Связь прервана", "error")
        else:
            self._set_status("Подключается…", "starting")
        if self._stop_requested or auth.get("state") not in ("required", "failed"):
            self.auth_hint.reset()
        elif auth.get("state") == "required":
            if self.auth_hint.show_auth(auth) and self.dashboard.isVisible():
                QTimer.singleShot(0, self.dashboard, self.dashboard.reveal_auth)
        elif auth.get("state") == "failed":
            self.auth_hint.show_error(auth.get("reason"))
        self._update_changes()
        self._refresh_workspace()

    def closeEvent(self, event: QCloseEvent) -> None:
        if self._changed_sections():
            choice = russian_question(self, "Несохранённые изменения",
                "Сохранить изменения всех разделов перед закрытием?",
                QMessageBox.Save | QMessageBox.Discard | QMessageBox.Cancel, QMessageBox.Save)
            if choice == QMessageBox.Cancel:
                event.ignore()
                return
            if choice == QMessageBox.Save and not self._save_all():
                event.ignore()
                return
        if self.process.state() != QProcess.NotRunning:
            choice = russian_question(self, "Бот работает", "Остановить бота и закрыть приложение?",
                                      QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
            if choice != QMessageBox.Yes:
                event.ignore()
                return
        self._restart_pending = False
        self._closing = True
        self._ui_state.update(width=self.width(), height=self.height())
        self._ui_state["splitters"] = {name: view.saved_sizes() for name, view in self._detail_views.items()}
        self._persist_preferences()
        self.auth_hint.reset()
        if self.process.state() != QProcess.NotRunning:
            try:
                self.process.write(b"STOP\n")
                self.process.closeWriteChannel()
            except RuntimeError:
                pass
            if not self.process.waitForFinished(2500):
                self.process.kill()
                self.process.waitForFinished(1000)
        self.testing_page.shutdown()
        self.model_catalog.shutdown()
        self.prompt_builder.shutdown()
        self.history_page.shutdown()
        self.dashboard.shutdown()
        self.safety_page.shutdown()
        self.local_context_page.shutdown()
        super().closeEvent(event)


def run_gui() -> int:
    app = QApplication(sys.argv)
    app.setWindowIcon(QIcon(str(resource_path("assets/app.ico"))))
    app.setStyle("Fusion")
    apply_theme(app, "dark")
    window = MainWindow()
    window.show()
    return app.exec()
