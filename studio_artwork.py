"""Orbit's native, resolution independent page horizon and session heading."""
from math import cos, sin, radians, ceil, pi
from random import Random
from weakref import ref
from PySide6.QtCore import Qt, QRectF, QVariantAnimation, QTimer, QPointF, QPoint, QEvent, QElapsedTimer, QObject
from PySide6.QtGui import QColor, QPainter, QPen, QRadialGradient, QLinearGradient, QPixmap, QRegion
from PySide6.QtWidgets import QApplication, QFrame, QHBoxLayout, QVBoxLayout, QSizePolicy, QWidget
from shiboken6 import isValid

from studio_theme import PALETTES
from ui_widgets import label
from studio_motion import SpringMotion, enabled, smooth


class TransitionEvents(QObject):
    """Keep native event-filter lifetime separate from the painted QWidget."""
    def __init__(self, owner):
        super().__init__(owner)
        self._owner = ref(owner)

    def eventFilter(self, watched, event):
        # Keep the borrowed event inside the native callback.
        kind = QEvent.type(event)
        owner = self._owner()
        if owner is None or not isValid(owner) or not isValid(watched):
            return False
        return owner._filter_event(watched, kind)


class CaptionTransition(QWidget):
    """Fade only the two generations of caption text, over the live sky."""
    def __init__(self, parent):
        super().__init__(parent)
        self.setAttribute(Qt.WA_TransparentForMouseEvents)
        self._old, self._new = QPixmap(), QPixmap()
        self._caption_children = []
        self._capture_pending = False
        self._progress, self._generation = 1., 0
        self._motion = QVariantAnimation(self)
        self._motion.setDuration(220)
        self._motion.setStartValue(0.)
        self._motion.setEndValue(1.)
        self._motion.valueChanged.connect(self._advance)
        self._motion.finished.connect(self.finish)
        self._events_filter = TransitionEvents(self)
        parent.installEventFilter(self._events_filter)
        self.hide()

    def _advance(self, value):
        self._progress = float(value)
        self.update()

    def start(self, previous):
        generation = self._generation
        self._old = previous
        self._capture_pending = True
        self._progress = 0.
        parent = self.parentWidget()
        self.setGeometry(parent.rect())
        self._caption_children = [child for child in parent.findChildren(QWidget)
                                  if not child.isHidden() and child is not self]
        for child in self._caption_children:
            child.installEventFilter(self._events_filter)
        self.raise_()
        self.show()

        def capture():
            if generation != self._generation:
                return
            if not self.parentWidget().isVisible() or not enabled():
                self.finish()
                return
            # The incoming text has now wrapped to the final caption width.
            self.hide()
            for child in self._caption_children:
                child.removeEventFilter(self._events_filter)
            incoming = self.snapshot()
            if generation != self._generation:
                return
            for child in self._caption_children:
                child.installEventFilter(self._events_filter)
            self._capture_pending = False
            self._new = incoming
            self.setGeometry(self.parentWidget().rect())
            self.show()
            self._motion.start()
        QTimer.singleShot(0, self, capture)

    def snapshot(self):
        widget = self.parentWidget()
        ratio = widget.devicePixelRatioF()
        result = QPixmap(ceil(widget.width() * ratio), ceil(widget.height() * ratio))
        result.setDevicePixelRatio(ratio)
        result.fill(Qt.transparent)
        painter = QPainter(result)
        widget.render(painter, QPoint(), QRegion(), QWidget.DrawChildren)
        painter.end()
        return result

    def finish(self):
        self._generation += 1
        self._motion.stop()
        self._capture_pending = False
        self.hide()
        for child in self._caption_children:
            child.removeEventFilter(self._events_filter)
            child.update()
        self._caption_children = []
        self._old, self._new = QPixmap(), QPixmap()

    def _filter_event(self, watched, kind):
        if watched is not self.parentWidget():
            return kind == QEvent.Paint
        if kind == QEvent.Resize and self._capture_pending:
            self.setGeometry(watched.rect())
        elif kind == QEvent.Hide or (kind == QEvent.Resize and self.isVisible()):
            self.finish()
        return False

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.SmoothPixmapTransform)
        progress = smooth(self._progress)
        if self._progress < .4:
            p.setOpacity(1 - smooth(self._progress / .4))
            p.drawPixmap(QPointF(0, -3 * progress), self._old)
        elif not self._new.isNull():
            p.setOpacity(smooth((self._progress - .4) / .6))
            p.drawPixmap(QPointF(0, 6 * (1 - progress)), self._new)


def _answers_caption(count):
    value = abs(int(count))
    if 11 <= value % 100 <= 14:
        word = "ответов"
    elif value % 10 == 1:
        word = "ответ"
    elif value % 10 in (2, 3, 4):
        word = "ответа"
    else:
        word = "ответов"
    return f"{word} за эфир"


class OrbitHeader(QFrame):
    def __init__(self, title, description, parent=None):
        super().__init__(parent)
        self._stream = False
        self.title = title
        self.description = description
        self.setObjectName("orbitHeader")
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Minimum)
        self._short = False
        self.setMinimumHeight(116)
        self._shift = 0.0
        self._parallax = QPointF()
        self._star_phase = 0.
        random = Random(73019)
        self._stars = tuple((random.uniform(.015, .985), random.uniform(.06, .92),
                             random.uniform(.5, 1.45), random.uniform(0, 2 * 3.14159),
                             random.uniform(.35, .9), random.uniform(55, 145),
                             random.random() < .12) for _ in range(42))
        self._star_clock = QElapsedTimer()
        self._star_window = None
        self._twinkle_timer = QTimer(self)
        self._twinkle_timer.setTimerType(Qt.PreciseTimer)
        self._twinkle_timer.setInterval(42)
        self._twinkle_timer.timeout.connect(self._twinkle)
        self._resume_timer = QTimer(self)
        self._resume_timer.setSingleShot(True)
        self._resume_timer.setInterval(100)
        self._resume_timer.timeout.connect(self.sync_star_motion)
        self._artwork_key = None
        self.setMouseTracking(True)
        self._motion = SpringMotion(self, 0., self._advance, frequency=20)
        self._pointer_motion = SpringMotion(self, (0, 0), self._advance_pointer, frequency=24)
        row = QHBoxLayout(self)
        row.setContentsMargins(14, 16, 14, 24)
        row.setSpacing(20)
        self.caption = QWidget()
        copy = QVBoxLayout(self.caption)
        copy.setContentsMargins(0, 0, 0, 0)
        copy.setSpacing(3)
        self.eyebrow = label("TWITCH AI BOT  /  СТУДИЯ", "eyebrow")
        copy.addWidget(self.eyebrow)
        copy.addWidget(title)
        copy.addWidget(description)
        row.addWidget(self.caption, 1)
        self.caption_transition = CaptionTransition(self.caption)
        self.stats = QFrame()
        metrics = QHBoxLayout(self.stats)
        metrics.setContentsMargins(0, 0, 0, 0)
        metrics.setSpacing(28)
        self.answers, self.queue = label("0", "heroValue"), label("0", "heroValue")
        self.answers_caption = label(_answers_caption(0), "muted")
        for value, caption in ((self.answers, self.answers_caption), (self.queue, label("в очереди", "muted"))):
            column = QVBoxLayout()
            column.setSpacing(2)
            column.addWidget(value)
            column.addWidget(caption)
            metrics.addLayout(column)
        row.addWidget(self.stats, 0, Qt.AlignBottom)
        for child in self.findChildren(QWidget):
            child.setAttribute(Qt.WA_TransparentForMouseEvents)

    def set_page(self, title, stream=False, description=None):
        previous = self.caption_transition.snapshot() if self.title.text() != title and self.isVisible() and enabled() else None
        self.caption_transition.finish()
        self.title.setText(title)
        if description is not None:
            self.description.setText(description)
        self._stream = stream
        self.stats.setVisible(stream and self.width() >= 650)
        if previous is not None:
            self.pause_background()
            self.caption_transition.start(previous)

    def update_state(self, state):
        self.answers.setText(str(state.answers))
        self.answers_caption.setText(_answers_caption(state.answers))
        self.queue.setText(str(state.queue))

    def _advance(self, value):
        self._shift = float(value)
        self.update()

    def _advance_pointer(self, value):
        self._parallax = QPointF(*value)
        self.update()

    def _move_pointer(self, target):
        self._pointer_motion.to((target.x(), target.y()) if enabled() else (0, 0))

    def reset_motion(self):
        self._resume_timer.stop()
        self._motion.reset(0.)
        self._pointer_motion.reset((0, 0))
        self.sync_star_motion()

    def pause_background(self):
        if enabled() and self.isVisible() and not self.window().isMinimized():
            self._twinkle_timer.stop()
            self._resume_timer.start()

    def sync_star_motion(self):
        if enabled() and self.isVisible() and not self.window().isMinimized():
            if self._resume_timer.isActive():
                return
            if not self._twinkle_timer.isActive():
                self._star_clock.start()
                self._twinkle_timer.start()
        else:
            self._twinkle_timer.stop()
            self._resume_timer.stop()

    def _twinkle(self):
        self._star_phase += self._star_clock.restart() / 1000
        self.update(self.rect().adjusted(0, 0, 0, -1))

    @staticmethod
    def _orbit_pose(seconds):
        # Independent long periods keep the horizon alive without a repeated
        # bobbing gesture. The light completes one orbit in three minutes.
        return (4 * sin(seconds * 2 * pi / 31),
                2.5 * sin(seconds * 2 * pi / 23),
                .65 * sin(seconds * 2 * pi / 37),
                .5 - .5 * cos(seconds * 2 * pi / 9),
                seconds * 2)

    def showEvent(self, event):
        super().showEvent(event)
        window = self.window().windowHandle()
        if self._star_window is not window:
            if self._star_window is not None:
                try:
                    self._star_window.windowStateChanged.disconnect(self._window_state_changed)
                except RuntimeError:
                    pass
            self._star_window = window
            if window is not None:
                window.windowStateChanged.connect(self._window_state_changed)
        self.sync_star_motion()

    def hideEvent(self, event):
        self._twinkle_timer.stop()
        self._resume_timer.stop()
        self._motion.reset(0.)
        self._pointer_motion.reset((0, 0))
        super().hideEvent(event)

    def _window_state_changed(self, *_):
        # Observe just the native state signal instead of routing every main
        # window event through a Python filter (including native teardown).
        QTimer.singleShot(0, self, self.sync_star_motion)

    def mouseMoveEvent(self, event):
        point = event.position()
        self._move_pointer(QPointF(2 * point.x() / max(1, self.width()) - 1,
                                  2 * point.y() / max(1, self.height()) - 1))
        super().mouseMoveEvent(event)

    def _move_horizon(self, value):
        self._motion.to(float(value) if enabled() else 0.)

    def enterEvent(self, event):
        self._move_horizon(4.0)
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._move_horizon(0)
        self._move_pointer(QPointF())
        super().leaveEvent(event)

    def set_short(self, short):
        self._short = short
        compact = short or self.width() < 900
        self.eyebrow.setVisible(not compact)
        self.layout().setContentsMargins(14, 4 if compact else 8, 14, 10 if compact else 16)
        self.setMinimumHeight(80 if compact else 116)

    def resizeEvent(self, event):
        self.stats.setVisible(self._stream and self.width() >= 650)
        self.set_short(self._short)
        super().resizeEvent(event)

    def _cache_artwork(self, theme):
        ratio, stats = self.devicePixelRatioF(), self.stats.isVisible()
        key = self.size(), theme, ratio, stats
        if key == self._artwork_key:
            return

        def layer(width, height):
            pixmap = QPixmap(ceil(width * ratio), ceil(height * ratio))
            pixmap.setDevicePixelRatio(ratio)
            pixmap.fill(Qt.transparent)
            return pixmap

        width, colors = self.width(), PALETTES[theme]
        # Cache the body in its own coordinates. Drift, hover and the
        # translucent pulse are composited independently at paint time.
        self._planet = layer(620, 330)
        p = QPainter(self._planet)
        p.setRenderHint(QPainter.Antialiasing)
        p.translate(310, 165)
        p.scale(310, 165)
        gradient = QRadialGradient(0, .2, 1.12)
        stops = ((0, "#02050B" if theme == "dark" else "#F7FAFF"),
                 (.47, "#02050B" if theme == "dark" else "#F7FAFF"),
                 (.59, "#102B56" if theme == "dark" else "#D7E8FF"),
                 (.68, "#3565B0" if theme == "dark" else "#A0C1F3"),
                 (.71, "#ABD7FF" if theme == "dark" else "#6E9BD7"),
                 (.73, "#0C55D4" if theme == "dark" else "#9CBCE9"),
                 (.88, colors["bg"]))
        for position, color in stops:
            gradient.setColorAt(position, QColor(color))
        p.setPen(Qt.NoPen)
        p.setBrush(gradient)
        p.drawEllipse(QRectF(-1, -1, 2, 2))
        p.end()

        self._foreground = layer(width, self.height())
        p = QPainter(self._foreground)
        p.setRenderHint(QPainter.Antialiasing)
        # Fade the artwork behind page copy instead of tinting its text.
        fade = QLinearGradient(0, 0, width, 0)
        opaque = QColor(colors["bg"])
        transparent = QColor(opaque)
        transparent.setAlpha(0)
        fade.setColorAt(0, opaque)
        fade.setColorAt(.42, opaque)
        if stats:
            shade = QColor(opaque)
            shade.setAlpha(180)
            fade.setColorAt(.62, transparent)
            fade.setColorAt(.8, shade)
        else:
            fade.setColorAt(.8, transparent)
        p.setOpacity(1)
        p.setPen(Qt.NoPen)
        p.setBrush(fade)
        p.drawRect(self.rect())
        p.setPen(QPen(QColor(colors["border"]), 1))
        p.drawLine(14, self.height() - 1, width - 14, self.height() - 1)
        p.end()
        self._artwork_key = key

    def paintEvent(self, event):
        super().paintEvent(event)
        theme = QApplication.instance().property("studioTheme") or "dark"
        colors = PALETTES[theme]
        self._cache_artwork(theme)
        p = QPainter(self)
        p.setRenderHints(QPainter.Antialiasing | QPainter.SmoothPixmapTransform)
        p.setClipRect(self.rect())
        # Paint the gradient in ellipse coordinates: a circular radial gradient
        # in window coordinates previously hid almost the entire illuminated rim.
        width = self.width()
        hover = self._shift / 4
        dx, dy = self._parallax.x(), self._parallax.y()
        sway_x, sway_y, tilt, breath, travel = self._orbit_pose(self._star_phase)
        p.save()
        p.translate(width - 225 + dx * 9 + sway_x, -67 + self._shift + dy * 5 + sway_y)
        p.rotate(-10 + dx * 1.4 + tilt)
        p.scale(310, 165)
        # A broad corona breathes outside the horizon, while the actual body
        # keeps its geometry. Use translucent gradients rather than blur effects.
        halo = QRadialGradient(0, .12, 1.35 + .065 * breath)
        halo.setColorAt(0, QColor(Qt.transparent))
        halo.setColorAt(.58, QColor(Qt.transparent))
        secondary = QColor(colors["glowSecondary"])
        secondary.setAlpha(round(15 + 22 * breath))
        halo.setColorAt(.72, secondary)
        glow = QColor(colors["glow"])
        glow.setAlpha(round(70 + 45 * hover + 78 * breath))
        halo.setColorAt(.83, glow)
        halo.setColorAt(1, QColor(Qt.transparent))
        p.setPen(Qt.NoPen)
        p.setBrush(halo)
        p.drawEllipse(QRectF(-1.55, -1.55, 3.1, 3.1))
        p.setOpacity(.95 if width >= 800 else .6)
        p.drawPixmap(QRectF(-1, -1, 2, 2), self._planet, QRectF(self._planet.rect()))
        # The crescent itself emits light as well; its pulse is independent of
        # the satellite and mouse hover, and never changes caption geometry.
        emission = QRadialGradient(0, .2, 1.12)
        emission.setColorAt(0, QColor(Qt.transparent))
        emission.setColorAt(.55, QColor(Qt.transparent))
        rim = QColor(colors["accent"])
        rim.setAlpha(round((12 + 78 * breath) * (1 if theme == "dark" else .65)))
        emission.setColorAt(.705, rim)
        rim.setAlpha(round(8 + 36 * breath))
        emission.setColorAt(.78, rim)
        emission.setColorAt(.91, QColor(Qt.transparent))
        emission.setColorAt(1, QColor(Qt.transparent))
        p.setBrush(emission)
        p.drawEllipse(QRectF(-1, -1, 2, 2))
        p.restore()
        p.save()
        p.translate(width - 220 + dx * 4 + sway_x * .65, 39 + self._shift + dy * 3 + sway_y * .65)
        p.rotate(-15 + tilt * .4)
        p.save()
        p.scale(290, 79)
        ring_glow = QRadialGradient(0, 0, 1.2)
        ring_glow.setColorAt(0, QColor(Qt.transparent))
        ring_glow.setColorAt(.73, QColor(Qt.transparent))
        aura = QColor(colors["glow"])
        aura.setAlpha(round((20 + 60 * breath) * (1 if theme == "dark" else .65)))
        ring_glow.setColorAt(1 / 1.2, aura)
        ring_glow.setColorAt(1, QColor(Qt.transparent))
        p.setPen(Qt.NoPen)
        p.setBrush(ring_glow)
        p.drawEllipse(QRectF(-1.2, -1.2, 2.4, 2.4))
        p.restore()
        p.setBrush(Qt.NoBrush)
        ring = QColor(colors["glow"])
        ring.setAlpha(round(64 + 70 * breath))
        p.setPen(QPen(ring, 1))
        p.drawEllipse(QRectF(-290, -79, 580, 158))
        p.setPen(Qt.NoPen)
        angle = radians(120 + dx * 9 + hover * 5 + travel)
        satellite = QPointF(290 * cos(angle), 79 * sin(angle))
        radius = 14 + hover * 5
        light = QRadialGradient(satellite, radius)
        tint = QColor(colors["glow"])
        tint.setAlpha(round(100 + hover * 65))
        light.setColorAt(0, tint)
        light.setColorAt(1, QColor(Qt.transparent))
        p.setBrush(light)
        p.drawEllipse(satellite, radius, radius)
        p.setBrush(QColor(colors["accent"]))
        p.drawEllipse(satellite, 3, 3)
        p.restore()
        p.drawPixmap(0, 0, self._foreground)
        p.setPen(Qt.NoPen)
        # Randomized once, stable through navigation and resize. Independent
        # sizes, phases and periods keep the sky irregular across the full header.
        for horizontal, vertical, radius, phase, rate, brightness, sparkle in self._stars:
            x = width * horizontal + dx * 2
            y = 5 + (self.height() - 14) * vertical + dy
            pulse = .5 + .5 * sin(self._star_phase * rate + phase)
            tint = QColor(colors["accent"])
            tint.setAlpha(round(25 + pulse * brightness))
            p.setBrush(tint)
            p.drawEllipse(QPointF(x, y), radius, radius)
            if sparkle:
                tint.setAlpha(round(tint.alpha() * .45))
                p.setPen(QPen(tint, .7))
                p.drawLine(QPointF(x - 3, y), QPointF(x + 3, y))
                p.drawLine(QPointF(x, y - 3), QPointF(x, y + 3))
                p.setPen(Qt.NoPen)
