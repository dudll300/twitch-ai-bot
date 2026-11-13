"""Native concept artwork; entirely local, responsive and quiet when idle.

``artwork(concept, kind="hero")`` returns a QWidget with ``selected(str)``
and ``set_motion(bool)``.  Signal's context nodes are real keyboard-accessible
buttons.  Other compositions are decorative, with a brief hover response.
"""

from math import cos, sin

from PySide6.QtCore import (
    QEasingCurve, QPointF, QRectF, QSize, Qt, QVariantAnimation, Signal,
)
from PySide6.QtGui import (
    QColor, QFont, QLinearGradient, QPainter, QPainterPath, QPen,
    QRadialGradient,
)
from PySide6.QtWidgets import QAbstractButton, QSizePolicy, QWidget


_CONCEPTS = {"glass", "lumen", "signal", "orbit"}
_DESCRIPTIONS = {
    "glass": "Glass — синие стеклянные ленты на глубоком тёмном фоне",
    "lumen": "Lumen — полупрозрачная папка и опаловые ленты на белом",
    "signal": "Signal — интерактивная карта контекста разговора",
    "orbit": "Orbit — кобальтовый горизонт и точные орбитальные линии",
}


def _color(value, alpha=None):
    color = QColor(value)
    if alpha is not None:
        color.setAlphaF(max(0.0, min(1.0, alpha)))
    return color


def _font(size, weight=QFont.Normal, spacing=None):
    font = QFont("Segoe UI")
    font.setPixelSize(size)
    font.setWeight(weight)
    if spacing is not None:
        font.setLetterSpacing(QFont.AbsoluteSpacing, spacing)
    return font


def _stroke(painter, path, color, width=1.0):
    painter.setBrush(Qt.NoBrush)
    painter.setPen(QPen(color, width, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
    painter.drawPath(path)


def _text(painter, x, y, text, color, size=11, weight=QFont.Normal):
    # Shapes use a wide logical canvas; captions retain readable pixel glyphs
    # when the artwork is placed inside a narrow inspector.
    anchor = painter.transform().map(QPointF(x, y))
    painter.save()
    painter.resetTransform()
    painter.setPen(color)
    painter.setFont(_font(size, weight))
    painter.drawText(anchor, text)
    painter.restore()


class ContextNode(QAbstractButton):
    """A painted button so parent/global styles cannot obscure map labels."""

    def __init__(self, text, description, parent):
        super().__init__(parent)
        self.setText(text)
        self.setAccessibleName(text)
        self.setAccessibleDescription(description)
        self.setToolTip(description)
        self.setCheckable(True)
        self.setAutoExclusive(True)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setCursor(Qt.PointingHandCursor)
        self.setMouseTracking(True)
        self._hover = 0.0
        self._motion = True
        self._animation = QVariantAnimation(self)
        self._animation.setDuration(180)
        self._animation.setEasingCurve(QEasingCurve.OutCubic)
        self._animation.valueChanged.connect(self._hover_changed)
        self.toggled.connect(self.update)

    def sizeHint(self):
        return QSize(138 if self.text() == "Без спойлеров" else 96, 38)

    def set_motion(self, enabled):
        self._motion = bool(enabled)
        self._animation.stop()
        if not enabled:
            self._hover = 1.0 if self.underMouse() else 0.0
            self.update()

    def _hover_changed(self, value):
        self._hover = float(value)
        self.update()

    def _set_hover(self, value):
        self._animation.stop()
        if self._motion:
            self._animation.setStartValue(self._hover)
            self._animation.setEndValue(float(value))
            self._animation.start()
        else:
            self._hover_changed(value)

    def enterEvent(self, event):
        self._set_hover(1)
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._set_hover(0)
        super().leaveEvent(event)

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key_Return, Qt.Key_Enter):
            self.click()
            event.accept()
            return
        super().keyPressEvent(event)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        rect = QRectF(self.rect()).adjusted(2.5, 2.5, -2.5, -2.5)
        checked = self.isChecked()
        fill = _color("#20201E") if checked else _color("#FFFDF8")
        if not checked and self._hover:
            fill = QColor.fromRgbF(1.0, .992 - .045 * self._hover, .972 - .080 * self._hover)
        painter.setBrush(fill)
        painter.setPen(QPen(_color("#20201E"), 1.1))
        painter.drawRoundedRect(rect, 7, 7)
        if self.hasFocus():
            painter.setBrush(Qt.NoBrush)
            painter.setPen(QPen(_color("#D84B35"), 2))
            painter.drawRoundedRect(rect.adjusted(-1.5, -1.5, 1.5, 1.5), 8.5, 8.5)
        painter.setPen(_color("#FFFDF5" if checked else "#20201E"))
        painter.setFont(_font(12, QFont.DemiBold))
        painter.drawText(rect, Qt.AlignCenter, self.text())


class ConceptArtwork(QWidget):
    selected = Signal(str)

    def __init__(self, concept, kind="hero", parent=None):
        super().__init__(parent)
        if concept not in _CONCEPTS:
            raise ValueError(f"Unknown artwork concept: {concept}")
        self.concept = concept
        self.kind = kind
        self.setObjectName("conceptArtwork")
        self.setAccessibleName(_DESCRIPTIONS[concept])
        self.setAccessibleDescription(
            "Выберите узел мышью или клавишами Tab и Пробел."
            if concept == "signal" else "Декоративная композиция концепции интерфейса."
        )
        self.setMinimumHeight(140)
        self.setMaximumHeight(220)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        self.setMouseTracking(True)
        self._motion = True
        self._hover = 0.0
        self._selection = 0.0
        self._hover_animation = self._animation(self._set_hover, 200)
        self._selection_animation = self._animation(self._set_selection, 180)
        self.nodes = []
        self.selected_node = "Контекст"
        if concept == "signal":
            meanings = (
                ("Ника", "Зритель и его предпочтения"),
                ("Сюжет", "Текущая тема разговора"),
                ("Без спойлеров", "Пожелание зрителя: не раскрывать сюжет"),
                ("Контекст", "Связь темы, истории разговора и личных предпочтений"),
                ("Ответ", "Ответ, который учитывает выбранный контекст"),
            )
            for text, description in meanings:
                node = ContextNode(text, description, self)
                node.clicked.connect(lambda checked=False, value=text: self._choose(value))
                node.setChecked(text == self.selected_node)
                self.nodes.append(node)

    def _animation(self, slot, duration):
        animation = QVariantAnimation(self)
        animation.setDuration(duration)
        animation.setEasingCurve(QEasingCurve.OutCubic)
        animation.valueChanged.connect(slot)
        return animation

    def sizeHint(self):
        return QSize(760, 196)

    def set_motion(self, enabled):
        self._motion = bool(enabled)
        self._hover_animation.stop()
        self._selection_animation.stop()
        self._hover = 1.0 if self.underMouse() else 0.0
        self._selection = 0.0
        for node in self.nodes:
            node.set_motion(enabled)
        self.update()

    def _set_hover(self, value):
        self._hover = float(value)
        self.update()

    def _set_selection(self, value):
        self._selection = float(value)
        self.update()

    def _choose(self, value):
        self.selected_node = value
        self._selection_animation.stop()
        if self._motion:
            self._selection_animation.setStartValue(1.0)
            self._selection_animation.setEndValue(0.0)
            self._selection_animation.start()
        else:
            self._set_selection(0)
        self.selected.emit(value)
        self.update()

    def enterEvent(self, event):
        self._animate_hover(1.0)
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._animate_hover(0.0)
        super().leaveEvent(event)

    def _animate_hover(self, value):
        self._hover_animation.stop()
        if self._motion:
            self._hover_animation.setStartValue(self._hover)
            self._hover_animation.setEndValue(value)
            self._hover_animation.start()
        else:
            self._set_hover(value)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if not self.nodes:
            return
        width, height = self.width(), self.height()
        wide = width >= 620
        positions = (
            (.12, .32), (.40, .18), (.15, .72), (.52, .48), (.84, .63)
        ) if wide else (
            (.15, .27), (.51, .27), (.22, .79), (.55, .53), (.84, .79)
        )
        for node, (x, y) in zip(self.nodes, positions):
            hint = node.sizeHint()
            node_width = min(hint.width(), max(74, int(width * .31)))
            left = max(8, min(width - node_width - 8, int(x * width - node_width / 2)))
            node_height = 30 if height < 170 else hint.height()
            top = max(23, min(height - node_height - 8, int(y * height - node_height / 2)))
            node.setGeometry(left, top, node_width, node_height)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHints(QPainter.Antialiasing | QPainter.TextAntialiasing)
        rect = QRectF(self.rect())
        clip = QPainterPath()
        clip.addRoundedRect(rect, 14 if self.concept != "signal" else 3, 14 if self.concept != "signal" else 3)
        painter.setClipPath(clip)
        if self.concept == "signal":
            self._paint_signal(painter, rect)
            return
        painter.scale(self.width() / 1000.0, self.height() / 220.0)
        getattr(self, "_paint_" + self.concept)(painter)

    def _paint_glass(self, painter):
        painter.fillRect(QRectF(0, 0, 1000, 220), _color("#0A142B"))
        glow = QRadialGradient(QPointF(570, 120), 380)
        glow.setColorAt(0, _color("#236AF2", .27 + self._hover * .06))
        glow.setColorAt(.6, _color("#0D438D", .12))
        glow.setColorAt(1, _color("#0A142B", 0))
        painter.fillRect(QRectF(0, 0, 1000, 220), glow)
        for index in range(7):
            shift = index * 3.7 + self._hover * 2
            band = QPainterPath(QPointF(180, 220 + shift))
            band.cubicTo(305, -50 + shift, 500, -28 + shift, 545, 70 + shift)
            band.cubicTo(600, 200 + shift, 785, 206 + shift, 918, -8 + shift)
            band.lineTo(938, -8 + shift)
            band.cubicTo(785, 239 + shift, 586, 219 + shift, 522, 86 + shift)
            band.cubicTo(473, -18 + shift, 340, -9 + shift, 219, 224 + shift)
            band.closeSubpath()
            gradient = QLinearGradient(210, 0, 884, 220)
            gradient.setColorAt(0, _color("#7ECFFF", .035))
            gradient.setColorAt(.30, _color("#286AFF", .12 + index * .025))
            gradient.setColorAt(.57, _color("#9CEEFF", .12 + index * .035))
            gradient.setColorAt(.78, _color("#286AFF", .10))
            gradient.setColorAt(1, _color("#D8FBFF", .03))
            painter.fillPath(band, gradient)
            _stroke(painter, band, _color("#9BE4FF", .06 + index * .017), .8)
        arc = QPainterPath(QPointF(87, 174))
        arc.cubicTo(283, 202, 334, 37, 537, 48)
        arc.cubicTo(680, 54, 826, 187, 1015, 120)
        _stroke(painter, arc, _color("#6EB6FE", .28), .8)
        for x, y in ((304, 131), (535, 48), (845, 150)):
            painter.setPen(Qt.NoPen)
            painter.setBrush(_color("#B1EDFF", .85))
            painter.drawEllipse(QPointF(x, y), 2.5, 2.5)
        _text(painter, 28, 32, "01 / GLASS", _color("#B5D5FF", .64), 10)
        _text(painter, 28, 198, "ПРОСТРАНСТВО ДЛЯ ЖИВОГО РАЗГОВОРА", _color("#94B7E4", .65), 10)

    def _paint_lumen(self, painter):
        painter.fillRect(QRectF(0, 0, 1000, 220), _color("#FBFBFD"))
        glow = QRadialGradient(QPointF(580, 135), 340)
        glow.setColorAt(0, _color("#CEC5F4", .29))
        glow.setColorAt(.55, _color("#C1DFFF", .12))
        glow.setColorAt(1, _color("#FFFFFF", 0))
        painter.fillRect(QRectF(0, 0, 1000, 220), glow)
        # Fine open connectors make the central object feel deliberately placed.
        for x, y, tx, ty in ((70, 66, 430, 91), (892, 45, 714, 90), (894, 177, 666, 170)):
            path = QPainterPath(QPointF(x, y))
            path.lineTo((x + tx) / 2, y)
            path.lineTo((x + tx) / 2, ty)
            path.lineTo(tx, ty)
            _stroke(painter, path, _color("#9F9FB7", .28), .8)
            painter.setPen(QPen(_color("#BCB9D3", .65), 1))
            painter.setBrush(_color("#FFFFFF"))
            painter.drawEllipse(QPointF(x, y), 3, 3)
        # A translucent back leaf with a real folder tab silhouette.
        painter.save()
        painter.translate(548, 110 - self._hover * 3)
        painter.rotate(-10)
        back = QPainterPath(QPointF(-143, 65))
        back.lineTo(-143, -58)
        back.quadTo(-143, -70, -130, -70)
        back.lineTo(-69, -70)
        back.quadTo(-61, -70, -55, -61)
        back.lineTo(-46, -49)
        back.lineTo(126, -49)
        back.quadTo(140, -49, 140, -35)
        back.lineTo(140, 65)
        back.closeSubpath()
        back_fill = QLinearGradient(-150, -75, 140, 75)
        back_fill.setColorAt(0, _color("#E4E0FB", .83))
        back_fill.setColorAt(.45, _color("#D0DDF9", .50))
        back_fill.setColorAt(1, _color("#F7F5FF", .74))
        painter.fillPath(back, back_fill)
        _stroke(painter, back, _color("#AAA6D2", .45), 1)
        painter.restore()
        # Folded, opalescent front ribbon; each edge remains crisp on white.
        front = QPainterPath(QPointF(401, 167))
        front.cubicTo(440, 114, 411, 41, 473, 33)
        front.cubicTo(547, 23, 521, 168, 586, 173)
        front.cubicTo(643, 178, 644, 66, 720, 66)
        front.lineTo(744, 86)
        front.cubicTo(663, 83, 677, 197, 589, 197)
        front.cubicTo(505, 197, 518, 67, 479, 63)
        front.cubicTo(449, 59, 474, 163, 428, 187)
        front.closeSubpath()
        ribbon = QLinearGradient(418, 44, 726, 194)
        ribbon.setColorAt(0, _color("#F5EDFF", .84))
        ribbon.setColorAt(.18, _color("#BCA0F0", .70))
        ribbon.setColorAt(.35, _color("#DFDDFA", .79))
        ribbon.setColorAt(.51, _color("#91BFF1", .70))
        ribbon.setColorAt(.71, _color("#E1D5F2", .83))
        ribbon.setColorAt(1, _color("#B5C5F8", .65))
        painter.fillPath(front, ribbon)
        _stroke(painter, front, _color("#AEABD4", .30), .8)
        shine = QPainterPath(QPointF(403, 169))
        shine.cubicTo(446, 115, 418, 43, 474, 35)
        shine.cubicTo(545, 25, 522, 169, 586, 175)
        shine.cubicTo(644, 179, 646, 69, 721, 68)
        _stroke(painter, shine, _color("#FFFFFF", .92), 1.6)
        _text(painter, 28, 31, "СОБРАНО В ОДНОМ МЕСТЕ", _color("#6B6A80"), 10)
        _text(painter, 28, 191, "От мысли к характеру.", _color("#6E6A86"), 13)
        _text(painter, 856, 200, "L / 02", _color("#AAA7BB"), 10)

    def _paint_signal(self, painter, rect):
        painter.fillRect(rect, _color("#F5F1E8"))
        painter.setPen(QPen(_color("#D4CCC0", .7), .7))
        for x in range(24, self.width(), 28):
            for y in range(22, self.height(), 28):
                painter.drawPoint(QPointF(x, y))
        centers = [QPointF(node.geometry().center()) for node in self.nodes]
        for left, right in ((0, 3), (1, 3), (2, 3), (3, 4)):
            if len(centers) < 5:
                break
            start, end = centers[left], centers[right]
            path = QPainterPath(start)
            middle = (start.x() + end.x()) / 2
            path.cubicTo(middle, start.y(), middle, end.y(), end.x(), end.y())
            active = self.nodes[left].isChecked() or self.nodes[right].isChecked()
            _stroke(painter, path, _color("#D45943" if active else "#9C968D", .9), 1.25 if active else .85)
        if len(centers) == 5:
            center = centers[3]
            painter.setPen(QPen(_color("#E76B4F", .25 + .30 * self._selection), 1))
            painter.setBrush(Qt.NoBrush)
            painter.drawEllipse(center, 68 + self._selection * 6, 51 + self._selection * 4)
        _text(painter, 18, 19, "КАРТА СМЫСЛА", _color("#79736B"), 9)
        if self.height() >= 170:
            _text(painter, 18, self.height() - 12, "Каждая связь меняет ответ.", _color("#726B63"), 10)

    def _paint_orbit(self, painter):
        painter.fillRect(QRectF(0, 0, 1000, 220), _color("#07090E"))
        # The measured grid is a coordinate surface, never fabricated metrics.
        painter.setPen(QPen(_color("#7889AE", .095), .65))
        for x in range(70, 1000, 86):
            painter.drawLine(QPointF(x, 28), QPointF(x, 220))
        for y in (44, 88, 132, 176):
            painter.drawLine(QPointF(28, y), QPointF(972, y))
        glow = QRadialGradient(QPointF(540, 182), 380)
        glow.setColorAt(0, _color("#266BFA", .28 + self._hover * .07))
        glow.setColorAt(.45, _color("#0A3A9D", .12))
        glow.setColorAt(1, _color("#0A1A4D", 0))
        painter.fillRect(QRectF(60, 0, 880, 220), glow)
        planet = QPainterPath(QPointF(185, 220))
        planet.cubicTo(278, 85, 755, 81, 888, 220)
        planet.closeSubpath()
        horizon_fill = QLinearGradient(0, 109, 0, 225)
        horizon_fill.setColorAt(0, _color("#3976F2", .72))
        horizon_fill.setColorAt(.12, _color("#1749BC", .55))
        horizon_fill.setColorAt(.5, _color("#061A5E", .39))
        horizon_fill.setColorAt(1, _color("#050C20", .8))
        painter.fillPath(planet, horizon_fill)
        horizon = QPainterPath(QPointF(185, 220))
        horizon.cubicTo(278, 85, 755, 81, 888, 220)
        _stroke(painter, horizon, _color("#6FA5FF", .08), 13)
        _stroke(painter, horizon, _color("#6FA5FF", .15), 6)
        _stroke(painter, horizon, _color("#B4D7FF", .95), 1.15)
        painter.save()
        painter.translate(530, 125)
        painter.rotate(-13)
        for index, (rx, ry) in enumerate(((340, 66), (376, 88), (411, 107))):
            painter.setBrush(Qt.NoBrush)
            painter.setPen(QPen(_color("#689CFF", .30 if index == 0 else .13), .75))
            painter.drawEllipse(QRectF(-rx, -ry, rx * 2, ry * 2))
        angle = -.56 + self._hover * .025
        point = QPointF(340 * cos(angle), 66 * sin(angle))
        painter.setPen(Qt.NoPen)
        painter.setBrush(_color("#91BBFF", .12))
        painter.drawEllipse(point, 8, 8)
        painter.setBrush(_color("#D4E8FF"))
        painter.drawEllipse(point, 2.7, 2.7)
        painter.restore()
        for x, number in ((70, "00"), (328, "03"), (586, "06"), (844, "09")):
            _text(painter, x, 30, number, _color("#78839E", .7), 9)
            painter.setPen(QPen(_color("#8F9DC0", .3), .7))
            painter.drawLine(QPointF(x, 37), QPointF(x, 43))
        _text(painter, 28, 198, "ТИХИЙ ФОКУС. ТОЧНЫЕ СВЯЗИ.", _color("#A6BDE1", .76), 10)
        _text(painter, 904, 198, "O / 04", _color("#6D80A3"), 10)


def artwork(concept: str, kind: str = "hero", parent=None) -> QWidget:
    """Return a fresh native artwork widget for one laboratory concept."""
    return ConceptArtwork(concept, kind=kind, parent=parent)
