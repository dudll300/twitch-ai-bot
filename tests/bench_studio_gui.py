"""Offline Studio microbenchmark. Set QT_SCALE_FACTOR before starting Python."""
import os
from math import ceil
from pathlib import Path
import sys
import tempfile
from time import perf_counter
from unittest.mock import patch

os.environ["QT_QPA_PLATFORM"] = "offscreen"
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from PySide6.QtCore import QAbstractAnimation, QEvent, QObject, QPoint, QPointF, QSize, Qt, QTimer
from PySide6.QtGui import QColor, QWheelEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QFrame

import gui
from studio_surfaces import GlowSurface
from studio_theme import PALETTES
from ui_widgets import Disclosure


class Probe(QObject):
    """Count only events delivered to the observed widgets."""
    def __init__(self, *widgets):
        super().__init__()
        self.paints = 0
        self.pixels = 0
        self.update_at = None
        for widget in widgets:
            widget.installEventFilter(self)

    def eventFilter(self, watched, event):
        kind = event.type()
        if kind == QEvent.UpdateRequest and self.update_at is None:
            self.update_at = perf_counter()
        if kind == QEvent.Paint:
            self.paints += 1
            self.pixels += sum(rect.width() * rect.height() for rect in event.region())
        return False


def until(ready, timeout=2):
    deadline = perf_counter() + timeout
    while not ready():
        if perf_counter() > deadline:
            raise TimeoutError("Expected Qt event did not arrive")
        QTest.qWait(1)


def distribution(name, samples):
    values = sorted(samples)
    p50, p95 = (values[ceil(p * len(values)) - 1] for p in (.50, .95))
    print(f"{name} (n={len(values)}) ms  p50={p50:.2f}  p95={p95:.2f}  max={values[-1]:.2f}")


def timers(window, state):
    active = [f"{type(t.parent()).__name__}/{t.interval()}ms"
              for t in window.findChildren(QTimer) if t.isActive()]
    print(f"timers {state}={len(active)}  {', '.join(sorted(active)) or '-'}")


def wheel(area, *, pixels=0, angle=0):
    viewport = area.viewport()
    point = QPoint(12, 12)
    event = QWheelEvent(QPointF(point), QPointF(viewport.mapToGlobal(point)),
                        QPoint(0, pixels), QPoint(0, angle), Qt.NoButton, Qt.NoModifier,
                        Qt.NoScrollPhase, False)
    QApplication.sendEvent(viewport, event)
    assert event.isAccepted()


def run(window):
    app = QApplication.instance()
    print(f"Studio GUI  Qt offscreen Fusion  1240x860  DPR={window.devicePixelRatioF():g}")
    window.resize(1240, 860)
    window.show()
    assert window.pages.currentWidget() is window.dashboard
    QTest.qWait(850)
    timers(window, "idle")
    header = Probe(window.orbit_header)
    start = perf_counter()
    QTest.qWait(1000)
    print(f"OrbitHeader idle paints={header.paints} in {(perf_counter()-start)*1000:.1f} ms")
    window.hide()
    QTest.qWait(250)
    timers(window, "hidden")
    window.show()
    window.animations_control.setChecked(False)
    QTest.qWait(250)
    timers(window, "reduced")
    header.paints = 0
    QTest.qWait(300)
    print(f"OrbitHeader reduced paints={header.paints} in 300 ms")
    window.animations_control.setChecked(True)
    QTest.qWait(300)

    events = Probe(window)
    def navigate(index):
        app.processEvents()
        events.update_at = None
        start = perf_counter()
        window._navigate(index)
        sync = perf_counter() - start
        app.processEvents()
        until(lambda: events.update_at is not None)
        return sync * 1000, (events.update_at - start) * 1000

    route = (gui.PAGE_HISTORY, gui.PAGE_BEHAVIOR, gui.PAGE_VIEWERS, gui.PAGE_AUTONOMOUS,
             gui.PAGE_LOCAL_CONTEXT, gui.PAGE_TESTING, gui.PAGE_SAFETY, gui.PAGE_CONNECTION,
             gui.PAGE_ACTIVITY)
    sync, first = navigate(route[0])
    print(f"cold Activity -> History ms  nav_sync={sync:.2f}  UpdateRequest={first:.2f}")
    for page in route[1:]:
        navigate(page)
    samples = [navigate(page) for page in route * 4]
    distribution("nav_sync", [sync for sync, _ in samples])
    distribution("nav_UpdateRequest", [first for _, first in samples])

    QTest.qWait(800)
    buttons = Probe(*window.nav_buttons)
    window._navigate(gui.PAGE_CONNECTION)
    QTest.qWait(800)
    print(f"NavigationSurface button paints Activity -> Settings={buttons.paints}")
    window.resize(1240, 620)  # Ensure enough scroll range even at 100%.
    QTest.qWait(250)
    area = window.settings_tabs.widget(0)
    bar = area.verticalScrollBar()
    assert bar.maximum() >= 72
    steps = []
    for pixels in (-8, 8) * 20:
        start = perf_counter()
        wheel(area, pixels=pixels)
        app.processEvents()
        steps.append((perf_counter() - start) * 1000)
    distribution("scroll_step (8 px + paint)", steps)
    tails = []
    for angle in (-120, 120, -120):
        before = bar.value()
        start = perf_counter()
        wheel(area, angle=angle)
        until(lambda: area._scroll.state() == QAbstractAnimation.Stopped)
        tails.append((perf_counter() - start) * 1000)
        assert bar.value() == before - 72 * angle // 120
    distribution("wheel_tail (72 px)", tails)

    window.resize(1240, 860)
    window._navigate(gui.PAGE_ACTIVITY)
    QTest.qWait(500)
    disclosure = next(d for d in window.dashboard.findChildren(Disclosure) if d.content.isAncestorOf(
        window.dashboard.inspector_title))
    disclosure.button.setChecked(True)
    QTest.qWait(850)
    glow = Probe(*window.dashboard.findChildren(GlowSurface))
    disclosure.button.setChecked(False)
    QTest.qWait(850)
    print(f"GlowSurface closing disclosure paints={glow.paints}  logical pixels={glow.pixels}")

    window._navigate(gui.PAGE_CONNECTION)
    window.settings_tabs.setCurrentIndex(1)
    QTest.qWait(750)
    card = next(c for c in window.settings_tabs.findChildren(QFrame, "card") if c.isVisible())
    sample = card.mapTo(window, QPoint(16, 16))
    # Read the actual flushed backing store, never force a QWidget repaint.
    def painted(theme):
        pixel = window.screen().grabWindow(window.winId(), sample.x(), sample.y(), 1, 1)
        assert not pixel.isNull()
        rgb = pixel.toImage().pixelColor(0, 0).getRgb()
        target = QColor(PALETTES[theme]["panelTop"]).getRgb()
        return max(abs(a - b) for a, b in zip(rgb, target)) <= 10

    changes = []
    for theme in ("light", "dark") * 3:
        assert not painted(theme)
        start = perf_counter()
        window.theme_control.setCurrentIndex(window.theme_control.findData(theme))
        app.processEvents()
        until(lambda: painted(theme))
        changes.append((perf_counter() - start) * 1000)
        QTest.qWait(100)
    distribution("theme first painted Settings card", changes)


def main():
    app = QApplication([])
    app.setStyle("Fusion")
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        (root / ".env").write_text("TWITCH_CHANNEL=studio_fixture\n", encoding="utf-8")
        with (patch.object(gui, "data_dir", return_value=root),
              patch.object(gui, "available_screen_size", return_value=QSize(1920, 1080)),
              patch("urllib.request.urlopen", side_effect=AssertionError("Offline fixture"))):
            window = gui.MainWindow()
            try:
                run(window)
            finally:
                window.close()
                app.processEvents()


if __name__ == "__main__":
    main()
