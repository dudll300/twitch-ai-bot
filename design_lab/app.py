"""Four independent Windows interface studies; no production application imports.

Run from the repository with ``python -m design_lab``. All interactions stay in
LabState and disappear when this window is closed.
"""
from copy import deepcopy
from pathlib import Path

from PySide6.QtCore import Qt, QTimer, QPropertyAnimation, QEasingCurve, QSize
from PySide6.QtGui import QIcon, QPixmap, QKeySequence, QShortcut, QColor
from PySide6.QtWidgets import (QApplication, QMainWindow, QWidget, QFrame, QLabel,
    QPushButton, QVBoxLayout, QHBoxLayout, QGridLayout, QScrollArea, QGraphicsOpacityEffect,
    QDialog, QSizePolicy)
from shiboken6 import isValid

from studio_icons import studio_icon
from .state import LabState, RESTART_PAGES
from .ui import THEMES, PAGE_INFO, text, button, row, column, combo, style_sheet, refresh_icons, prepare_fonts
from .artwork import artwork
from .screens import build_screen

HERE = Path(__file__).resolve().parent
LOGO = HERE.parent / 'assets' / 'app.png'
CONCEPTS = tuple(THEMES)
SCENARIOS = {'Эфир': 'live', 'Пауза': 'stopped', 'Ошибка AI': 'error', 'Пусто': 'empty'}
LABELS = {'glass': 'Glass', 'lumen': 'Lumen', 'signal': 'Signal', 'orbit': 'Orbit'}


def vbox(widget, margin=0, gap=16):
    lay = QVBoxLayout(widget)
    lay.setContentsMargins(margin, margin, margin, margin)
    lay.setSpacing(gap)
    return lay


class ConceptView(QWidget):
    """A composition, sharing data and actions with the comparison controller."""
    def __init__(self, owner, concept, compact=False):
        super().__init__()
        self.owner, self.state, self.concept = owner, owner.state, concept
        self.page = owner.current_page
        self.compact = compact
        self.setObjectName('conceptRoot')
        self.setAttribute(Qt.WA_StyledBackground, True)
        self.setStyleSheet(style_sheet(concept))
        self.setMinimumWidth(0)
        self.compose()
        refresh_icons(self, concept)
        # A dark editorial navigation needs its own semantic foreground.
        if concept == 'signal':
            for b in self.nav.findChildren(QPushButton):
                name = b.property('iconName')
                if name:
                    b.setIcon(studio_icon(name, '#161616' if b.isChecked() else '#d5d3cc'))

    def notify(self, s):
        self.owner.notify(s)

    def navigate(self, page):
        self.owner.navigate(page)

    def rebuild(self):
        self.owner.rebuild()

    def edit(self, key, value):
        self.state.edit(self.page, key, value)
        self.owner.refresh_footer()

    def save_current(self):
        self.owner.save_current()

    def test_question(self, question):
        result = self.state.simulated_test(question, self.state.get('testing', 'profile', 'Общий'))
        self.owner.test_result = result
        self.notify('Демонстрационный ответ готов')
        self.rebuild()
        return result

    @property
    def test_result(self):
        return self.owner.test_result

    @test_result.setter
    def test_result(self, value):
        self.owner.test_result = value

    def brand(self, large=False):
        logo = QLabel()
        logo.setPixmap(QPixmap(str(LOGO)).scaled(36, 36, Qt.KeepAspectRatio, Qt.SmoothTransformation))
        logo.setFixedSize(36, 36)
        logo.setAccessibleName('Логотип AI Twitch Bot')
        if self.concept == 'lumen' or (self.compact and self.concept == 'signal'):
            holder = QWidget()
            layout = QHBoxLayout(holder)
            layout.setContentsMargins(0, 0, 0, 0)
            layout.addWidget(logo, 0, Qt.AlignCenter)
            return holder
        wordmark = text('studio' if self.concept != 'orbit' else 'STUDIO /', 'section')
        name = row(logo, wordmark)
        name.layout().setStretch(0, 0)
        name.layout().setStretch(1, 1)
        return name

    def navigation(self, vertical=False, numbers=False):
        self.nav = QFrame()
        self.nav.setObjectName('nav')
        lay = QVBoxLayout(self.nav) if vertical else QHBoxLayout(self.nav)
        lay.setContentsMargins(10, 10, 10, 10)
        lay.setSpacing(3 if vertical else 2)
        if vertical:
            lay.addWidget(self.brand())
            lay.addSpacing(26 if not self.compact else 8)
        short = ['Эфир', 'История', 'Характер', 'Зрители', 'Участие', 'Знания', 'Тест', 'Защита', 'Связь']
        for index, (page, (title, icon, _)) in enumerate(PAGE_INFO.items()):
            label = title if vertical and not self.compact else short[index]
            if self.concept == 'lumen' and vertical:
                label = ''
            if self.compact and vertical:
                label = ''
            if numbers and label:
                label = f'{index + 1:02d}   {label}'
            b = button(label, lambda p=page: self.navigate(p), 'nav', icon=icon if vertical else None)
            b.setCheckable(True)
            b.setChecked(page == self.page)
            b.setAccessibleName(title)
            b.setToolTip(title)
            if not label:
                b.setFixedSize(45, 43)
                b.setIconSize(QSize(22, 22))
            elif not vertical:
                b.setMinimumWidth(0)
                b.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
            lay.addWidget(b, 0 if vertical else 1)
        if vertical:
            lay.addStretch(1)
            if not self.compact and self.concept == 'signal':
                lay.addWidget(text('CONTEXT IS\nEVERYTHING.', 'section'))
                lay.addWidget(text('AI TWITCH BOT\nЭКСПЕРИМЕНТ  /  02', 'eyebrow'))
            if self.concept == 'lumen':
                info = text('L', 'section')
                info.setAlignment(Qt.AlignCenter)
                lay.addWidget(info)
        return self.nav

    def session_controls(self):
        status = {'live': '● В эфире', 'stopped': 'Ⅱ Сессия на паузе',
                  'error': 'AI недоступен', 'empty': 'Первое знакомство'}[self.state.scenario]
        chip = text(status, 'badge')
        chip.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Preferred)
        chip.setFixedHeight(32)
        toggle = button('Остановить' if self.state.running else 'Запустить', self.owner.toggle_running,
                        'primary', 'stop' if self.state.running else 'play')
        toggle.setObjectName('sessionToggle')
        controls = row(chip, toggle)
        controls.setMaximumHeight(42)
        controls.layout().setStretch(0, 0)
        controls.layout().setStretch(1, 0)
        return controls

    def heading(self):
        title, _, description = PAGE_INFO[self.page]
        idx = list(PAGE_INFO).index(self.page) + 1
        if self.concept == 'signal':
            head = column(text(f'LIVE COMPANION   /   {idx:02d}', 'eyebrow'), text(title, 'title'), text(description, 'muted'))
        elif self.concept == 'orbit':
            head = column(text(f'WORKSPACE   /   {idx:02d} — 09', 'eyebrow'), text(title, 'title'), text(description, 'muted'))
        else:
            head = column(text('#studio_demo  /  Личная студия', 'eyebrow'), text(title, 'title'), text(description, 'muted'))
        head.layout().setSpacing(5)
        if self.compact:
            head.layout().addWidget(self.session_controls())
            return head
        result = row(head, self.session_controls())
        result.layout().setStretch(0, 1)
        result.layout().setStretch(1, 0)
        return result

    def compose(self):
        outer = vbox(self, 0, 0)
        vertical = self.concept in ('lumen', 'signal')
        if vertical:
            wrap = QWidget()
            layout = QHBoxLayout(wrap)
            layout.setContentsMargins(18 if self.concept == 'lumen' else 0, 16 if self.concept == 'lumen' else 0, 0, 0)
            layout.setSpacing(0)
            nav = self.navigation(True, self.concept == 'signal')
            nav.setFixedWidth(66 if self.concept == 'lumen' or self.compact else 215)
            layout.addWidget(nav)
            layout.addWidget(self.workspace(), 1)
            outer.addWidget(wrap, 1)
        else:
            top = row(self.brand(), text('AI TWITCH BOT   /   ' + ('CONTROL ROOM' if self.concept == 'orbit' else 'LIVE COMPANION'), 'eyebrow'))
            top.layout().setContentsMargins(26, 14, 26, 0)
            outer.addWidget(top)
            nav = self.navigation()
            outer.addWidget(nav)
            outer.addWidget(self.workspace(), 1)

    def workspace(self):
        area = QScrollArea()
        area.setWidgetResizable(True)
        area.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        area.setMinimumWidth(0)
        content = QWidget()
        lay = vbox(content, 24 if not self.compact else 14, 20)
        lay.addWidget(self.heading())
        main, aside = build_screen(self, self.page)
        main.setMinimumWidth(0)
        aside.setMinimumWidth(0)
        art = artwork(self.concept)
        art.set_motion(self.state.motion)
        art.selected.connect(lambda node: self.notify(f'Контекст: {node}'))
        t = THEMES[self.concept]
        caption = column(text(t['name'] + ' / ' + t['ref'], 'eyebrow'), text(t['subtitle'], 'muted'))
        caption.layout().setSpacing(4)
        if self.concept == 'glass':
            # Original blue atmosphere and top navigation, kept apart from the new studies.
            intro = row(column(text('Пространство для\nживого общения', 'section'), caption), art)
            intro.layout().setStretch(0, 2)
            intro.layout().setStretch(1, 3)
            lay.addWidget(intro)
            lay.addWidget(column(main, aside) if self.compact else self.split(main, aside, 3, 2))
        elif self.concept == 'lumen':
            # An open paper workspace with a translucent right-hand folio.
            folio = QFrame()
            folio.setObjectName('inspector')
            fl = vbox(folio, 18, 18)
            fl.addWidget(text('YOUR LIVE COMPANION', 'eyebrow'))
            fl.addWidget(art)
            fl.addWidget(caption)
            fl.addWidget(aside)
            fl.addStretch(1)
            lay.addWidget(column(main, folio) if self.compact else self.split(main, folio, 7, 4))
        elif self.concept == 'signal':
            # A context ribbon and editorial two-column sheet, rather than a card dashboard.
            if self.page in ('stream', 'knowledge', 'behavior', 'testing'):
                lay.addWidget(art)
            else:
                art.setMaximumHeight(150)
                lay.addWidget(row(caption, art))
            lay.addWidget(column(main, aside) if self.compact else self.split(main, aside, 3, 2))
            lay.addWidget(text('01  ЧАТ    →    02  КОНТЕКСТ    →    03  ОТВЕТ', 'eyebrow'))
        else:
            # Hard architectural grid, broad blue horizon and large open typography.
            banner = row(column(text('LIVE / ' + ('ON AIR' if self.state.running else 'STANDBY'), 'eyebrow'),
                                text('28' if self.state.scenario != 'empty' else '00', 'big'),
                                text('ответов за сессию', 'muted')), art)
            banner.layout().setStretch(0, 1)
            banner.layout().setStretch(1, 3)
            lay.addWidget(banner)
            lay.addWidget(column(main, aside) if self.compact else self.split(main, aside, 1, 1))
            lay.addWidget(caption)
        lay.addStretch(1)
        area.setWidget(content)
        return area

    def split(self, a, b, aw, bw):
        w = QWidget()
        w.setMinimumWidth(0)
        lay = QHBoxLayout(w)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(16 if self.concept != 'orbit' else 1)
        lay.addWidget(a, aw, Qt.AlignTop)
        lay.addWidget(b, bw, Qt.AlignTop)
        return w


class LabWindow(QMainWindow):
    def __init__(self, state=None):
        prepare_fonts()
        super().__init__()
        self.state = state or LabState()
        self.concept = 'glass'
        self.current_page = self.state.selected_page
        self.test_result = ''
        self.message = 'Интерактивные концепции · все данные демонстрационные'
        self._compact = False
        self._rebuilding = False
        self._comparison = None
        self.setWindowTitle('AI Twitch Bot — Design Lab')
        self.setWindowIcon(QIcon(str(LOGO)))
        self.setMinimumSize(800, 480)
        self.resize(1360, 980)
        self.holder = QWidget()
        self.holder.setObjectName('lab')
        self.holder.setStyleSheet('''
            QWidget#lab { background:#161b23; }
            QFrame#labToolbar, QFrame#labFooter { background:#161b23; color:#e9edf4; }
            QFrame#labToolbar QLabel, QFrame#labFooter QLabel { color:#c1cad8; font:12px "Segoe UI"; }
            QFrame#labToolbar QPushButton, QFrame#labFooter QPushButton { color:#e9edf4; background:#222c39; border:1px solid #465267; border-radius:7px; padding:7px 11px; font:13px "Segoe UI"; }
            QFrame#labToolbar QPushButton:checked { color:#101820; background:#d9eaff; border-color:#d9eaff; }
            QFrame#labToolbar QPushButton:hover, QFrame#labFooter QPushButton:hover { border-color:#d9eaff; }
            QFrame#labToolbar QPushButton:focus, QFrame#labFooter QPushButton:focus { border:2px solid #d9eaff; }
            QFrame#labToolbar QComboBox { color:#eef5ff; background:#222c39; border:1px solid #465267; padding:5px; min-width:75px; font:12px "Segoe UI"; }
            QFrame#labToolbar QComboBox QAbstractItemView { background:#222c39; color:#eef5ff; selection-background-color:#3a506c; }
        ''')
        self.layout = vbox(self.holder, 0, 0)
        self.toolbar = self.make_toolbar()
        self.layout.addWidget(self.toolbar)
        self.stage = QWidget()
        self.stage_layout = vbox(self.stage, 0, 0)
        self.layout.addWidget(self.stage, 1)
        self.footer = self.make_footer()
        self.layout.addWidget(self.footer)
        self.setCentralWidget(self.holder)
        self.rebuild(animate=False)
        for n, concept in enumerate(CONCEPTS, 1):
            shortcut = QShortcut(QKeySequence(f'Ctrl+{n}'), self)
            shortcut.activated.connect(lambda c=concept: self.set_concept(c))
        QShortcut(QKeySequence.Save, self).activated.connect(self.save_current)
        QShortcut(QKeySequence('Ctrl+Shift+C'), self).activated.connect(self.show_compare)
        self.resize_timer = QTimer(self)
        self.resize_timer.setSingleShot(True)
        self.resize_timer.setInterval(130)
        self.resize_timer.timeout.connect(self._apply_breakpoint)

    def make_toolbar(self):
        w = QFrame()
        w.setObjectName('labToolbar')
        lay = QHBoxLayout(w)
        lay.setContentsMargins(16, 9, 16, 9)
        lay.setSpacing(6)
        title = text('DESIGN LAB', 'eyebrow')
        title.setFixedWidth(72)
        lay.addWidget(title)
        self.concept_buttons = {}
        for n, concept in enumerate(CONCEPTS, 1):
            b = button(f'{n:02d}  {LABELS[concept]}', lambda c=concept: self.set_concept(c))
            b.setCheckable(True)
            b.setFixedWidth(90)
            b.setToolTip(f'{THEMES[concept]["ref"]} · Ctrl+{n}')
            b.setAccessibleName(f'Концепция {LABELS[concept]}')
            self.concept_buttons[concept] = b
            lay.addWidget(b)
        lay.addStretch(1)
        self.scenario_combo = combo(list(SCENARIOS), next(k for k, v in SCENARIOS.items() if v == self.state.scenario), self.change_scenario)
        self.scenario_combo.setAccessibleName('Демонстрационный сценарий')
        self.scenario_combo.setMaximumWidth(130)
        self.scenario_combo.setFixedWidth(108)
        lay.addWidget(self.scenario_combo)
        self.motion_button = button('Движение', self.toggle_motion)
        self.motion_button.setFixedWidth(80)
        self.motion_button.setCheckable(True)
        self.motion_button.setChecked(self.state.motion)
        self.motion_button.setToolTip('Короткие переходы и реакция на наведение')
        lay.addWidget(self.motion_button)
        self.compare_button = button('Сравнить', self.show_compare)
        self.compare_button.setFixedWidth(90)
        lay.addWidget(self.compare_button)
        return w

    def make_footer(self):
        w = QFrame()
        w.setObjectName('labFooter')
        lay = QHBoxLayout(w)
        lay.setContentsMargins(18, 10, 18, 10)
        self.status_label = text(self.message, 'muted')
        self.status_label.setMinimumWidth(0)
        lay.addWidget(self.status_label, 1)
        self.reset_button = button('Отменить', self.reset_current)
        self.save_button = button('Сохранить', self.save_current)
        self.restart_button = button('Перезапустить', self.restart)
        self.restart_button.setToolTip('Применить сохранённые настройки к демонстрационной сессии')
        for b in (self.reset_button, self.save_button, self.restart_button):
            lay.addWidget(b)
        return w

    def refresh_footer(self):
        page = self.current_page
        dirty = self.state.dirty(page) and page not in ('stream', 'history', 'testing')
        pending = page in self.state.pending_restart
        self.save_button.setVisible(page not in ('stream', 'history', 'testing'))
        self.reset_button.setVisible(page not in ('stream', 'history', 'testing'))
        self.save_button.setEnabled(dirty)
        self.reset_button.setEnabled(dirty)
        self.restart_button.setVisible(bool(self.state.pending_restart))
        if dirty:
            status = 'Черновик · ' + ('после сохранения потребуется перезапуск' if self.state.running and page in RESTART_PAGES else 'применится при сохранении')
        elif pending:
            status = 'Сохранено · сессия использует прежние настройки до перезапуска'
        else:
            status = self.message
        self.status_label.setText(status)
        self.status_label.setAccessibleName(status)

    def notify(self, s):
        self.message = str(s)
        self.refresh_footer()

    def set_concept(self, concept):
        if concept not in CONCEPTS:
            raise ValueError(concept)
        self.concept = concept
        self.rebuild()

    def navigate(self, page):
        if page not in PAGE_INFO:
            raise ValueError(page)
        self.current_page = page
        self.state.selected_page = page
        self.rebuild()

    def rebuild(self, animate=True):
        if self._rebuilding:
            return
        self._rebuilding = True
        try:
            previous_animation = getattr(self, 'animation', None)
            if previous_animation is not None and isValid(previous_animation):
                previous_animation.stop()
                previous_animation.deleteLater()
            self.animation = None
            while self.stage_layout.count():
                item = self.stage_layout.takeAt(0)
                item.widget().hide()
                item.widget().deleteLater()
            self._compact = self.width() < 1080
            self.view = ConceptView(self, self.concept, self._compact)
            self.stage_layout.addWidget(self.view)
            for c, b in self.concept_buttons.items():
                b.setChecked(c == self.concept)
            self.refresh_footer()
            if animate and self.state.motion and self.isVisible():
                self.effect = QGraphicsOpacityEffect(self.view)
                self.view.setGraphicsEffect(self.effect)
                self.animation = QPropertyAnimation(self.effect, b'opacity', self)
                self.animation.setDuration(170 if self.concept != 'lumen' else 220)
                self.animation.setStartValue(.45)
                self.animation.setEndValue(1.)
                self.animation.setEasingCurve(QEasingCurve.OutCubic)
                self.animation.finished.connect(lambda v=self.view: v.setGraphicsEffect(None))
                self.animation.finished.connect(self.animation.deleteLater)
                self.animation.start()
        finally:
            self._rebuilding = False

    def save_current(self):
        self.notify(self.state.save(self.current_page))
        self.rebuild(animate=False)

    def reset_current(self):
        self.notify(self.state.reset(self.current_page))
        self.rebuild()

    def toggle_running(self):
        self.notify(self.state.toggle_running())
        self.sync_scenario()
        self.rebuild()

    def restart(self):
        self.notify(self.state.restart())
        self.sync_scenario()
        self.rebuild()

    def sync_scenario(self):
        self.scenario_combo.blockSignals(True)
        self.scenario_combo.setCurrentText(next(k for k, v in SCENARIOS.items() if v == self.state.scenario))
        self.scenario_combo.blockSignals(False)

    def change_scenario(self, label):
        self.notify(self.state.set_scenario(SCENARIOS[label]))
        self.rebuild()

    def toggle_motion(self):
        self.state.motion = not self.state.motion
        self.motion_button.setChecked(self.state.motion)
        self.rebuild(animate=False)

    def _apply_breakpoint(self):
        compact = self.width() < 1080
        self.motion_button.setVisible(self.width() >= 1000)
        if compact != self._compact:
            self.rebuild(animate=False)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if hasattr(self, 'resize_timer'):
            self.resize_timer.start()

    def show_compare(self):
        """A common-state contact sheet; choosing a tile opens its live study."""
        dialog = QDialog(self)
        dialog.setWindowTitle('Сравнение · ' + PAGE_INFO[self.current_page][0])
        dialog.resize(1200, 900)
        dialog.setMinimumSize(780, 600)
        dialog.setStyleSheet('QDialog { background:#161b23; } QLabel { color:#e9edf4; font:14px "Segoe UI"; } QPushButton { color:#f1f7ff; background:#222c39; border:1px solid #465267; padding:7px; } QPushButton:hover { border-color:#c1ddff; }')
        outer = vbox(dialog, 16, 12)
        outer.addWidget(text('Один экран · одно состояние · четыре направления', 'section'))
        outer.addWidget(text('Снимки текущего экрана. Нажмите на концепцию, чтобы продолжить взаимодействие в ней.', 'muted'))
        grid = QGridLayout()
        for i, c in enumerate(CONCEPTS):
            study = ConceptView(self, c, False)
            study.setAttribute(Qt.WA_DontShowOnScreen, True)
            study.resize(1260, 940)
            study.ensurePolished()
            study.show()
            QApplication.processEvents()
            pix = study.grab()
            study.hide()
            study.deleteLater()
            b = QPushButton()
            b.setIcon(QIcon(pix))
            b.setIconSize(QSize(530, 348))
            b.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
            b.setMinimumSize(320, 220)
            b.setAccessibleName('Открыть ' + LABELS[c])
            b.setToolTip(THEMES[c]['subtitle'])
            def choose(concept=c):
                dialog.accept()
                self.set_concept(concept)
            b.clicked.connect(choose)
            tile = column(text(LABELS[c] + ' / ' + THEMES[c]['ref']), b)
            grid.addWidget(tile, i // 2, i % 2)
        outer.addLayout(grid, 1)
        outer.addWidget(button('Вернуться к макету', dialog.accept))
        self._comparison = dialog
        dialog.open()


def main():
    app = QApplication.instance() or QApplication([])
    app.setStyle('Fusion')
    window = LabWindow()
    # Fit into the usable desktop while retaining a useful first composition.
    screen = app.primaryScreen().availableGeometry()
    window.resize(min(1360, screen.width() - 40), min(980, screen.height() - 55))
    window.show()
    return app.exec()
