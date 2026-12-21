"""Native regressions from the Orbit visual review; temporary data, no APIs."""
import gc
import os
from pathlib import Path
import sys
import tempfile
from time import perf_counter
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from PySide6.QtCore import Qt, QSize, QPoint, QPointF, QEvent, QAbstractAnimation
from PySide6.QtGui import QColor, QPalette, QMouseEvent, QEnterEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QStyle, QStyleOptionSpinBox, QStyleOptionComboBox, QWidget, QListWidget
from shiboken6 import isValid

import gui
from studio_theme import PALETTES, apply_theme
from studio_rows import RowSelectionMotion
from studio_controls import NumberInput, OrbitScrollArea
from ui_widgets import NoWheelComboBox, MasterDetail, card


def near(actual, expected):
    target = QColor(expected)
    return max(abs(a - b) for a, b in zip(actual.getRgb()[:3], target.getRgb()[:3])) < 5


def check_theme_and_row_lifetime(app):
    host = QWidget()
    host.show()
    for iteration, theme in enumerate(("light", "dark") * 3):
        branch = QWidget(host)
        branch.hide()
        view = QListWidget(branch)
        selection = RowSelectionMotion(view)
        view.addItems(["First", "Second"])
        view.setCurrentRow(0)
        for choice in (theme, "light" if theme == "dark" else "dark", theme):
            apply_theme(app, choice)
        if iteration % 3:
            branch.show()
            assert view.palette().color(QPalette.Text).name() == PALETTES[theme]["text"].lower()
            view.resize(310, 120)  # Queue selection work just before deletion.
        branch.deleteLater()
        app.sendPostedEvents(None, QEvent.DeferredDelete)
        assert not isValid(branch) and not isValid(selection)
        # A previous sibling can disappear while walking a snapshot of children.
        app._studio_theme_refresh.refresh(branch)
    host.deleteLater()
    app.sendPostedEvents(None, QEvent.DeferredDelete)
    app.processEvents()
    gc.collect()


def main():
    app = QApplication([])
    app.setStyle("Fusion")
    apply_theme(app, "dark")
    check_theme_and_row_lifetime(app)
    timings = []
    popup_count = 0
    with tempfile.TemporaryDirectory() as directory:
        with patch.object(gui, "data_dir", return_value=Path(directory)), patch.object(gui, "available_screen_size", return_value=QSize(1920, 1080)), patch("urllib.request.urlopen", side_effect=AssertionError("No API calls in UI fixtures")):
            window = gui.MainWindow()
            window.show()
            QTest.qWait(450)
            window.animations_control.setChecked(False)
            # Preference changes must never rebuild the global stylesheet tree.
            with patch.object(app, "setStyleSheet", side_effect=AssertionError("Unnecessary global restyle")):
                window.animations_control.setChecked(True)
                window.animations_control.setChecked(False)
                for theme in ("light", "dark"):
                    start = perf_counter()
                    window.theme_control.setCurrentIndex(window.theme_control.findData(theme))
                    app.processEvents()
                    timings.append(round((perf_counter() - start) * 1000))
                    c = PALETTES[theme]
                    assert near(window.palette().color(QPalette.Window), c["bg"])
                    assert near(window.page_title.palette().color(QPalette.Text), c["text"])
                    for size in (QSize(1240, 860), QSize(800, 480)):
                        window.resize(size)
                        for index in range(len(gui.PAGES)):
                            window._navigate(index)
                            app.processEvents()
                            for combo in window.pages.currentWidget().findChildren(NoWheelComboBox):
                                if not combo.isVisible():
                                    continue
                                assert near(combo.palette().color(QPalette.Base), c["input"])
                                combo.showPopup()
                                app.processEvents()
                                popup = combo.view().window()
                                assert not popup.mask().contains(QPoint(0, 0)), "Square popup underlay"
                                assert popup.mask().contains(popup.rect().center())
                                image = popup.grab().toImage()
                                point = QPoint(4, popup.height() // 2)
                                color = image.pixelColor(point)
                                assert color.alpha() == 255 and near(color, c["raised"]), (theme, color.name())
                                assert popup.height() <= min(420, window.height()), (
                                    "Combo popup overflowed window", combo.accessibleName(), popup.height(), window.height()
                                )
                                popup_count += 1
                                combo.hidePopup()
                            for spin in window.pages.currentWidget().findChildren(NumberInput):
                                if not spin.isVisible():
                                    continue
                                option = QStyleOptionSpinBox()
                                spin.initStyleOption(option)
                                for control in (QStyle.SC_SpinBoxUp, QStyle.SC_SpinBoxDown):
                                    rect = spin.style().subControlRect(QStyle.CC_SpinBox, option, control, spin)
                                    assert spin.rect().adjusted(2, 2, -2, -2).contains(rect), (spin.accessibleName(), rect)
                            for area in window.pages.currentWidget().findChildren(OrbitScrollArea):
                                ancestor = area.parentWidget()
                                pane_scroll = False
                                while ancestor is not None and not isinstance(ancestor, OrbitScrollArea):
                                    if isinstance(ancestor, MasterDetail):
                                        pane_scroll = True
                                    ancestor = ancestor.parentWidget()
                                if ancestor is not None:
                                    continue
                                bar = area.verticalScrollBar()
                                if area.isVisible() and bar.isVisible():
                                    right = bar.mapTo(window, QPoint(bar.width(), 0)).x()
                                    boundary = area.mapTo(window, QPoint(area.width(), 0)).x() if pane_scroll else window.width()
                                    assert 0 <= boundary - right <= 12, (index, boundary - right)
                        window._navigate(gui.PAGE_AUTONOMOUS)
                        app.processEvents()
                        mode = window.autonomous_page.mode
                        for selection in range(mode.count()):
                            mode.setCurrentIndex(selection)
                            mode.clearFocus()
                            app.processEvents()
                            width = mode.width()
                            for focused in (True, False):
                                if focused:
                                    mode.setFocus(Qt.TabFocusReason)
                                else:
                                    mode.clearFocus()
                                app.processEvents()
                                option = QStyleOptionComboBox()
                                mode.initStyleOption(option)
                                text = mode.style().subControlRect(QStyle.CC_ComboBox, option, QStyle.SC_ComboBoxEditField, mode)
                                assert mode.width() == width, "Mode selector resizes on focus"
                                visible = mode.fontMetrics().elidedText(mode.currentText(), Qt.ElideMiddle, text.width() - 6)
                                assert visible == mode.currentText(), (theme, size, mode.currentText(), mode.width(), text.width(), focused)
                        window._navigate(gui.PAGE_LOCAL_CONTEXT)
                        context = window.local_context_page
                        heights = []
                        for tab in (0, 1, 0):
                            context.knowledge_tabs.setCurrentIndex(tab)
                            app.processEvents()
                            heights.append(context.system_card.height())
                            assert all(not area.isAncestorOf(context.knowledge_tabs) for area in context.findChildren(OrbitScrollArea))
                            if tab == 0 and size.width() == 1240:
                                assert not context.stack.currentWidget().verticalScrollBar().maximum(), "Hidden editor stretches empty state"
                        assert max(heights) - min(heights) <= 2, heights
                        assert max(heights) < 115, heights
            assert popup_count >= 20
            # Rounding the native popup must retain keyboard selection and lifecycle safety
            # across visible/hidden combos, live resizes, theme changes and deletion.
            for iteration in range(24):
                combo = NoWheelComboBox()
                combo.addItems(["First", "Second", "Third"])
                if iteration % 2 == 0:
                    combo.show()
                combo.showPopup()
                app.processEvents()
                popup = combo.view().window()
                assert not popup.mask().contains(QPoint(0, 0)), "Square popup underlay"
                assert popup.mask().contains(popup.rect().center())
                if iteration % 3 == 0:
                    popup.resize(popup.width() + 24, popup.height() + 12)
                    app.processEvents()
                    assert not popup.mask().contains(QPoint(0, 0))
                if iteration % 4 == 0:
                    QTest.keyClick(combo.view(), Qt.Key_End)
                    QTest.keyClick(combo.view(), Qt.Key_Return)
                    assert combo.currentIndex() == 2
                elif iteration % 4 == 1:
                    QTest.keyClick(combo.view(), Qt.Key_Escape)
                else:
                    combo.hidePopup()
                app.processEvents()
                assert not combo.view().window().isVisible()
                combo.close()
                combo.deleteLater()
            app.sendPostedEvents(None, QEvent.DeferredDelete)
            app.processEvents()
            gc.collect()
            # The shared card must actually paint a gradient in both themes.
            panel, _ = card()
            panel.resize(300, 160)
            panel.show()
            app.processEvents()
            image = panel.grab().toImage()
            assert image.pixelColor(20, 20) != image.pixelColor(280, 140)
            panel.close()
            panel.deleteLater()
            # Pointer parallax is finite, eases back on leave and stops with motion off.
            window._navigate(gui.PAGE_ACTIVITY)
            window.animations_control.setChecked(True)
            header = window.orbit_header
            app.sendEvent(header, QEnterEvent(QPointF(10, 10), QPointF(10, 10), QPointF(header.mapToGlobal(QPoint(10, 10)))))
            point = QPointF(header.width() * .9, header.height() * .8)
            app.sendEvent(header, QMouseEvent(QEvent.MouseMove, point, QPointF(header.mapToGlobal(point.toPoint())), Qt.NoButton, Qt.NoButton, Qt.NoModifier))
            for _ in range(60):
                if header._motion.state() == QAbstractAnimation.Stopped and header._pointer_motion.state() == QAbstractAnimation.Stopped:
                    break
                QTest.qWait(20)
            assert header._shift > 3.9 and header._parallax.x() > .7
            assert header._motion.state() == QAbstractAnimation.Stopped
            app.sendEvent(header, QEvent(QEvent.Leave))
            for _ in range(60):
                if header._motion.state() == QAbstractAnimation.Stopped and header._pointer_motion.state() == QAbstractAnimation.Stopped:
                    break
                QTest.qWait(20)
            assert header._shift == 0 and header._parallax == QPointF()
            app.sendEvent(header, QEnterEvent(QPointF(10, 10), QPointF(10, 10), QPointF(header.mapToGlobal(QPoint(10, 10)))))
            window.animations_control.setChecked(False)
            assert header._shift == 0 and header._parallax == QPointF()
            assert header._pointer_motion.state() == QAbstractAnimation.Stopped
            window.close()
    print(f"Orbit polish: {popup_count} popup checks, step bounds, theme colors, mode captions, stable knowledge strip, scroll placement and finite hover passed. Theme changes: {timings} ms.")


if __name__ == "__main__":
    main()
