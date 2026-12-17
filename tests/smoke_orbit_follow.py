"""Disclosure visibility, interruption-safe tabs and asynchronous row selection."""
import os
from pathlib import Path
import sys
import tempfile
from threading import Event
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from PySide6.QtCore import Qt, QSize, QPoint, QPointF, QAbstractAnimation
from PySide6.QtGui import QWheelEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QVBoxLayout, QStackedWidget, QLineEdit, QWidget
import gui
from message_history import MessageHistory
from studio_controls import OrbitScrollArea, StudioTabs
from studio_surfaces import GlowSurface
from ui_widgets import Disclosure, card, label


def wait_for(predicate, message, timeout=2500):
    for _ in range(timeout // 20):
        if predicate():
            return
        QTest.qWait(20)
    assert predicate(), message


def stopped(motion):
    return motion.state() == QAbstractAnimation.Stopped


def area_of(widget):
    parent = widget.parentWidget()
    while parent is not None and not isinstance(parent, OrbitScrollArea):
        parent = parent.parentWidget()
    assert parent is not None
    return parent


def wheel(area):
    target = area.viewport()
    point = QPoint(10, 10)
    event = QWheelEvent(QPointF(point), QPointF(target.mapToGlobal(point)), QPoint(), QPoint(0, 120), Qt.NoButton, Qt.NoModifier, Qt.NoScrollPhase, False)
    QApplication.sendEvent(target, event)


def main():
    app = QApplication([])
    app.setStyle("Fusion")
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        (root / ".env").write_text("TWITCH_CHANNEL=fixture_channel\nTWITCH_BOT_NAME=fixture_bot\nTWITCH_CLIENT_ID=fixture_client\nAI_API_KEY=fixture_key\n", encoding="utf-8")
        store = MessageHistory(root)
        ids = [store.add("reward", "sent", viewer="fixture", question=f"Question {i}", answer=f"Answer {i}", sent_text=f"Answer {i}") for i in range(4)]
        with patch.object(gui, "data_dir", return_value=root), patch.object(gui, "available_screen_size", return_value=QSize(1920, 1080)), patch("urllib.request.urlopen", side_effect=AssertionError("No APIs in UI fixtures")):
            window = gui.MainWindow()
            window.show()
            for theme in ("dark", "light"):
                window.animations_control.setChecked(False)
                window.theme_control.setCurrentIndex(window.theme_control.findData(theme))
                for size in (QSize(1240, 860), QSize(800, 480)):
                    window.resize(size)
                    window._navigate(gui.PAGE_ACTIVITY)
                    app.processEvents()
                    targets = [row for row in window.dashboard.findChildren(Disclosure) if row.title in ("Настройки сессии", "Технический журнал")]
                    targets.append(window.testing_page.catalog_disclosure)
                    for disclosure in targets:
                        window.animations_control.setChecked(False)
                        window._navigate(gui.PAGE_TESTING if disclosure is window.testing_page.catalog_disclosure else gui.PAGE_ACTIVITY)
                        disclosure.button.setChecked(False)
                        app.processEvents()
                        area = area_of(disclosure)
                        bar = area.verticalScrollBar()
                        top = disclosure.button.mapTo(area.widget(), QPoint()).y()
                        bar.setValue(max(0, top + disclosure.button.height() - area.viewport().height() + 8))
                        app.processEvents()
                        before = bar.value()
                        window.animations_control.setChecked(True)
                        QTest.mouseClick(disclosure.button, Qt.LeftButton)
                        QTest.qWait(80)
                        first = disclosure.content.mapTo(area.viewport(), QPoint()).y()
                        assert first < area.viewport().height() - 40, (disclosure.title, size, first, area.viewport().height())
                        assert bar.value() >= before, "Opening jumped backwards"
                        wait_for(lambda: stopped(disclosure._reveal_motion) and not disclosure._visibility_pending, "Disclosure did not settle")
                        assert area._reveal_owner is None
                        top = disclosure.button.mapTo(area.viewport(), QPoint()).y()
                        first = disclosure.content.mapTo(area.viewport(), QPoint()).y()
                        assert top >= -2 and first <= area.viewport().height() - 40, (disclosure.title, size, top, first)
                        if disclosure is window.testing_page.catalog_disclosure and area.viewport().height() >= 340:
                            model_top = window.testing_page.models.mapTo(area.viewport(), QPoint()).y()
                            assert model_top < area.viewport().height() - 40, "Comparison models are still below the viewport"
                        QTest.mouseClick(disclosure.button, Qt.LeftButton)
                        wait_for(lambda: stopped(disclosure._reveal_motion) and not disclosure._visibility_pending, "Collapse did not settle")
                        assert area._reveal_owner is None
                        assert not disclosure.reveal.isVisible()
                        top = disclosure.button.mapTo(area.viewport(), QPoint()).y()
                        assert -2 <= top < area.viewport().height(), "Closing lost the disclosure heading"
                        QTest.mouseClick(disclosure.button, Qt.LeftButton)
                        QTest.qWait(50)
                        wheel(area)
                        assert area._reveal_owner is None, "Auto-follow ignored manual scrolling"
                        window.animations_control.setChecked(False)
                        disclosure.button.setChecked(False)
            window.resize(1240, 860)
            window._navigate(gui.PAGE_HISTORY)
            page = window.history_page
            wait_for(lambda: page._detail_id == ids[-1], "History fixture did not load")
            window.animations_control.setChecked(True)
            old = page.answer.toPlainText()
            entered, release = Event(), Event()
            real_detail = MessageHistory.detail
            def slow_detail(store, **kwargs):
                entered.set()
                assert release.wait(3)
                return real_detail(store, **kwargs)
            with patch.object(MessageHistory, "detail", slow_detail):
                page.entries.setCurrentRow(1)
                wait_for(entered.is_set, "Detail read did not start")
                assert page.answer.toPlainText() == old, "Selecting a row cleared the previous answer"
                assert all(not button.isEnabled() for button in page.copy_buttons)
                release.set()
                wait_for(lambda: page._detail_id == ids[-2], "New detail did not arrive")
            assert page.answer.toPlainText() == "Answer 2"
            assert all(button.isEnabled() for button in page.copy_buttons)
            assert page.answer.isVisible()
            selection = page.entries.itemDelegate().selection
            page.entries.setCurrentRow(2)
            QTest.qWait(45)
            assert selection.motion.state() == QAbstractAnimation.Running
            item, position = page.entries.currentItem(), selection.motion.value()
            page._events.put(("page", page._tokens["page"], {"rows": page._rows[:], "more": page._more}, ""))
            page._drain()
            assert page.entries.currentItem() is item, "Unchanged history refresh rebuilt the rows"
            assert selection.motion.value() == position and not stopped(selection.motion), "Refresh interrupted the selection spring"
            page.entries.setCurrentRow(3)
            wait_for(lambda: page._detail_id == ids[0] and stopped(selection.motion), "Rapid row navigation did not settle")
            assert page.answer.toPlainText() == "Answer 0"
            assert page.answer.isVisible() and page.entries.currentRow() == 3
            window.close()
    # Each incoming editor is immediately interactive, even mid-indicator.
    tabs = StudioTabs()
    tabs.resize(520, 360)
    for caption in ("First", "Second"):
        surface = GlowSurface()
        layout = QVBoxLayout(surface)
        panel, body = card("Identical chrome")
        body.addWidget(label(caption))
        body.addWidget(QLineEdit())
        layout.addWidget(panel)
        tabs.addTab(surface, caption)
    tabs.show()
    app.processEvents()
    app.setProperty("animations", True)
    stack = tabs.findChild(QStackedWidget)
    with patch.object(QWidget, "grab", side_effect=AssertionError("Captured the tab")):
        for iteration in range(12):
            previous = tabs.currentWidget()
            tabs.setCurrentIndex(1 - tabs.currentIndex())
            current = tabs.currentWidget()
            assert stack.currentWidget() is current and current.isVisible() and not previous.isVisible()
            editor = current.findChild(QLineEdit)
            editor.setFocus()
            QTest.keyClicks(editor, "a")
            assert editor.text() == "a" * (iteration // 2 + 1)
            assert not stopped(tabs.tabBar()._motion)
            QTest.qWait(20)
    wait_for(lambda: stopped(tabs.tabBar()._motion), "Rapid tabs did not settle")
    assert tabs.tabBar()._indicator.center() == tabs.tabBar().tabRect(tabs.currentIndex()).toRectF().center()
    assert all(surface.testAttribute(Qt.WA_OpaquePaintEvent) for surface in tabs.findChildren(GlowSurface))
    tabs.close()
    print("Orbit follow: anchored disclosures, manual takeover, async details, travelling selection and immediate tab input passed.")


if __name__ == "__main__":
    main()
