"""Shared native controls and semantic theme tokens for the concept lab."""
from pathlib import Path
import os
from PySide6.QtCore import Qt
from PySide6.QtGui import QFontDatabase, QFont
from PySide6.QtWidgets import (QWidget, QFrame, QLabel, QPushButton, QLineEdit,
                              QCheckBox, QVBoxLayout, QHBoxLayout, QSizePolicy)
from studio_icons import studio_icon
from ui_widgets import NoWheelComboBox, ScrollPlainTextEdit

THEMES = {
    'glass': dict(name='Glass', subtitle='Глубина · свет · прозрачность', ref='Сохранённая концепция',
                  bg='#081222', surface='#11243b', raised='#193650', ink='#edf6ff', muted='#a9bfd4',
                  line='#304b65', accent='#70d7ff', onaccent='#061724', soft='#19394f',
                  radius=20, font='Segoe UI', display='Segoe UI', title=36),
    'lumen': dict(name='Lumen', subtitle='Спокойная студия для живого разговора', ref='По мотивам Lifemed',
                  bg='#f4f5f8', surface='#ffffff', raised='#eeedf9', ink='#22242d', muted='#606779',
                  line='#d9dce5', accent='#313b90', onaccent='#ffffff', soft='#e9e9f7',
                  radius=23, font='Segoe UI', display='Segoe UI Variable Display', title=42),
    'signal': dict(name='Signal', subtitle='Разговор складывается из связей', ref='По мотивам KÏOKU',
                   bg='#f1f0e9', surface='#faf9f3', raised='#e9e7df', ink='#161616', muted='#62605a',
                   line='#c8c6bd', accent='#b93027', onaccent='#ffffff', soft='#f5dad2',
                   radius=2, font='Segoe UI', display='Bahnschrift', title=46),
    'orbit': dict(name='Orbit', subtitle='Всё, что происходит в эфире. В одном поле.', ref='По мотивам Sui',
                  bg='#06080c', surface='#0b1018', raised='#111d2c', ink='#f4f8ff', muted='#a0adbf',
                  line='#2b3543', accent='#b9dbff', onaccent='#07111f', soft='#152b4a',
                  radius=0, font='Segoe UI', display='Segoe UI Variable Display', title=48),
}

PAGE_INFO = {
    'stream': ('Эфир', 'messages', 'Ваш разговор с аудиторией — здесь и сейчас.'),
    'history': ('История', 'history', 'Ответы, запросы и решения в одной ленте.'),
    'behavior': ('Характер бота', 'sliders', 'Настройте голос, который узнают ваши зрители.'),
    'viewers': ('Зрители', 'users', 'Личный контекст делает разговор живым.'),
    'autonomy': ('Участие в эфире', 'sparkles', 'Точное появление в подходящий момент.'),
    'knowledge': ('Знания канала', 'book', 'Локальные шутки, правила и маленькая история канала.'),
    'testing': ('Песочница', 'flask', 'Попробуйте вопрос до настоящего эфира.'),
    'safety': ('Безопасность', 'shield', 'Границы общения остаются под вашим контролем.'),
    'settings': ('Настройки', 'plug', 'Подключения и привычки вашей студии.'),
}


def prepare_fonts():
    """Qt's Windows offscreen plugin doesn't discover the system font directory."""
    if not QFontDatabase.families():
        fonts = Path(os.environ.get('WINDIR', 'C:/Windows')) / 'Fonts'
        for filename in ('segoeui.ttf', 'segoeuib.ttf', 'segoeuil.ttf', 'seguisb.ttf',
                         'bahnschrift.ttf', 'consola.ttf'):
            path = fonts / filename
            if path.is_file():
                QFontDatabase.addApplicationFont(str(path))
    from PySide6.QtWidgets import QApplication
    QApplication.setFont(QFont('Segoe UI', 10))


def text(s, role='body'):
    w = QLabel(str(s))
    w.setTextFormat(Qt.PlainText)
    w.setProperty('role', role)
    w.setWordWrap(True)
    w.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
    w.setMinimumWidth(0)
    w.setTextInteractionFlags(Qt.TextSelectableByMouse)
    return w


def button(s, callback=None, role='default', icon=None):
    w = QPushButton(s)
    w.setProperty('role', role)
    w.setCursor(Qt.PointingHandCursor)
    w.setAccessibleName(s)
    w.setMinimumHeight(38)
    if icon:
        w.setProperty('iconName', icon)
    if callback:
        w.clicked.connect(lambda checked=False: callback())
    return w


def column(*widgets):
    w = QWidget()
    w.setMinimumWidth(0)
    lay = QVBoxLayout(w)
    lay.setContentsMargins(0, 0, 0, 0)
    lay.setSpacing(14)
    for child in widgets:
        if child is not None:
            lay.addWidget(child)
    return w


def row(*widgets):
    w = QWidget()
    w.setMinimumWidth(0)
    lay = QHBoxLayout(w)
    lay.setContentsMargins(0, 0, 0, 0)
    lay.setSpacing(12)
    for child in widgets:
        if child is not None:
            lay.addWidget(child, 1)
    return w


def box(*widgets, title=None, tag=None):
    w = QFrame()
    w.setProperty('role', 'panel')
    w.setMinimumWidth(0)
    lay = QVBoxLayout(w)
    lay.setContentsMargins(22, 20, 22, 22)
    lay.setSpacing(14)
    if tag:
        lay.addWidget(text(tag, 'eyebrow'))
    if title:
        lay.addWidget(text(title, 'section'))
    for child in widgets:
        if child is not None:
            lay.addWidget(child)
    return w


def field(title, widget, hint=''):
    label = text(title, 'field')
    label.setBuddy(widget)
    widget.setAccessibleName(title)
    return column(label, widget, text(hint, 'muted') if hint else None)


def input_line(value, callback, placeholder=''):
    w = QLineEdit(str(value))
    w.setMinimumWidth(0)
    w.setPlaceholderText(placeholder)
    w.setMinimumHeight(40)
    w.textEdited.connect(callback)
    return w


def input_text(value, callback, minheight=120):
    w = ScrollPlainTextEdit()
    w.setPlainText(str(value))
    w.setMinimumWidth(0)
    w.setMinimumHeight(minheight)
    w.setMaximumHeight(max(minheight, 220))
    w.textChanged.connect(lambda: callback(w.toPlainText()))
    return w


def combo(options, current, callback):
    w = NoWheelComboBox()
    w.setMinimumWidth(0)
    w.addItems([str(x) for x in options])
    w.setCurrentText(str(current))
    w.setMinimumHeight(40)
    w.currentTextChanged.connect(callback)
    return w


def check(label, checked, callback):
    w = QCheckBox(label)
    w.setChecked(bool(checked))
    w.setAccessibleName(label)
    w.setMinimumHeight(32)
    w.toggled.connect(callback)
    return w


def metric(value, label):
    return column(text(str(value), 'metric'), text(label, 'muted'))


def style_sheet(concept):
    t = THEMES[concept]
    r = t['radius']
    return f'''
    QWidget {{ color:{t['ink']}; font-family:"{t['font']}"; font-size:14px; }}
    QWidget#conceptRoot {{ background:{t['bg']}; }}
    QLabel {{ background:transparent; border:0; }}
    QLabel[role="muted"] {{ color:{t['muted']}; font-size:12px; }}
    QLabel[role="eyebrow"] {{ color:{t['muted']}; font-family:Consolas; font-size:11px; letter-spacing:1px; }}
    QLabel[role="field"] {{ font-size:13px; font-weight:600; }}
    QLabel[role="heading"] {{ font-size:16px; font-weight:600; }}
    QLabel[role="quote"] {{ font-size:20px; font-weight:400; }}
    QLabel[role="mono"] {{ font-family:Consolas; font-size:12px; color:{t['muted']}; }}
    QLabel[role="section"] {{ font-size:20px; font-weight:600; font-family:"{t['display']}"; }}
    QLabel[role="title"] {{ font-size:{t['title']}px; font-family:"{t['display']}"; font-weight:400; }}
    QLabel[role="metric"] {{ font-size:42px; font-weight:300; font-family:"{t['display']}"; }}
    QLabel[role="big"] {{ font-size:62px; font-weight:300; font-family:"{t['display']}"; }}
    QLabel[role="accent"] {{ color:{t['accent']}; font-size:16px; font-weight:600; }}
    QLabel[role="badge"] {{ background:{t['soft']}; border-radius:10px; padding:7px 12px; color:{t['accent']}; font-size:12px; }}
    QFrame[role="panel"] {{ background:{t['surface']}; border:1px solid {t['line']}; border-radius:{r}px; }}
    QFrame#inspector {{ background:{t['raised']}; border:1px solid {t['line']}; border-radius:{r}px; }}
    QFrame#nav {{ background:{t['surface']}; border:0; border-radius:{r}px; }}
    QFrame#footer {{ background:{t['surface']}; border-top:1px solid {t['line']}; }}
    QPushButton {{ background:transparent; border:1px solid {t['line']}; border-radius:{min(r,12)}px; padding:8px 14px; text-align:center; }}
    QPushButton:hover {{ background:{t['soft']}; border-color:{t['accent']}; }}
    QPushButton:pressed {{ background:{t['raised']}; }}
    QPushButton:checked {{ background:{t['soft']}; border-color:{t['accent']}; }}
    QPushButton:focus {{ border:2px solid {t['accent']}; }}
    QPushButton:disabled {{ color:{t['muted']}; border-color:{t['line']}; }}
    QPushButton[role="primary"] {{ background:{t['accent']}; color:{t['onaccent']}; border-color:{t['accent']}; font-weight:600; }}
    QPushButton[role="primary"]:hover {{ background:{t['ink']}; color:{t['bg']}; }}
    QPushButton[role="nav"] {{ border:0; text-align:left; padding:11px 13px; color:{t['muted']}; }}
    QPushButton[role="nav"]:checked {{ color:{t['ink']}; background:{t['soft']}; }}
    QPushButton[role="pill"] {{ border-radius:18px; }}
    QLineEdit, QPlainTextEdit, QComboBox, QSpinBox {{ color:{t['ink']}; background:{t['bg']}; border:1px solid {t['line']}; border-radius:{min(r,11)}px; padding:9px; selection-background-color:{t['accent']}; selection-color:{t['onaccent']}; }}
    QLineEdit:focus, QPlainTextEdit:focus, QComboBox:focus, QSpinBox:focus {{ border:2px solid {t['accent']}; }}
    QSpinBox::up-button, QSpinBox::down-button {{ width:22px; background:{t['soft']}; border:0; }}
    QComboBox::drop-down {{ border:0; width:24px; }}
    QComboBox QAbstractItemView {{ background:{t['surface']}; color:{t['ink']}; selection-background-color:{t['soft']}; border:1px solid {t['line']}; }}
    QCheckBox {{ spacing:10px; }}
    QCheckBox::indicator {{ width:19px; height:19px; border:1px solid {t['muted']}; border-radius:5px; background:{t['surface']}; }}
    QCheckBox::indicator:checked {{ background:{t['accent']}; border:4px solid {t['surface']}; outline:1px solid {t['accent']}; }}
    QScrollArea {{ border:0; background:transparent; }}
    QScrollArea > QWidget > QWidget {{ background:transparent; }}
    QScrollBar:vertical {{ background:transparent; width:7px; margin:0; }}
    QScrollBar::handle:vertical {{ background:{t['line']}; min-height:30px; border-radius:3px; }}
    QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height:0; }}
    QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{ background:transparent; }}
    QToolTip {{ background:{t['surface']}; color:{t['ink']}; border:1px solid {t['line']}; padding:6px; }}
    ''' + ('''
    QFrame#nav { background:#151515; border-radius:0; }
    QFrame#nav QLabel { color:#f1f0e9; }
    QFrame#nav QPushButton[role="nav"] { color:#c7c5bd; border-radius:0; }
    QFrame#nav QPushButton[role="nav"]:checked { background:#f1f0e9; color:#161616; }
    QFrame[role="panel"] { border:0; border-top:1px solid #c8c6bd; background:transparent; }
    ''' if concept == 'signal' else '')


def refresh_icons(root, concept):
    for w in root.findChildren(QPushButton):
        name = w.property('iconName')
        if name:
            color = THEMES[concept]['onaccent'] if w.property('role') == 'primary' else THEMES[concept]['ink']
            w.setIcon(studio_icon(name, color))
