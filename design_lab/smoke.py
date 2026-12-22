"""Offscreen rendering and interaction checks for the isolated concept lab.

Run ``python -m design_lab.smoke`` from the project directory. Add
``--screenshots`` to save the wide matrix and compact stream previews.
"""

import argparse
import os
from pathlib import Path
import sys

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from PySide6.QtCore import QPoint, Qt, QTimer
from PySide6.QtGui import QFontDatabase, QFontMetrics
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QAbstractButton, QDialog, QLineEdit, QWidget
from ui_widgets import ScrollPlainTextEdit

from design_lab.state import LabState, PAGE_TITLES
from design_lab.ui import THEMES


def settle(app):
    app.processEvents()
    QTest.qWait(30)
    app.processEvents()


def visible_controls(root):
    controls = root.findChildren(QAbstractButton) + root.findChildren(QLineEdit)
    return [widget for widget in controls
            if widget.isVisibleTo(root) and widget.width() > 0 and widget.height() > 0]


def assert_horizontal_bounds(window, root, label):
    """Check every on-screen control against all actual clipping ancestors."""
    failures = []
    tested = 0
    for control in visible_controls(root):
        control_top = control.mapTo(window, QPoint(0, 0))
        control_bottom = control_top.y() + control.height()
        # Vertical scrolling is expected. Test only controls reaching the window.
        if control_bottom <= 0 or control_top.y() >= window.height():
            continue
        tested += 1
        ancestor = control.parentWidget()
        while ancestor is not None:
            origin = control.mapTo(ancestor, QPoint(0, 0))
            clip = ancestor.contentsRect()
            vertically_intersects = origin.y() + control.height() > clip.top() and origin.y() < clip.bottom() + 1
            if vertically_intersects and (origin.x() < clip.left() - 2 or
                                          origin.x() + control.width() > clip.right() + 3):
                name = control.accessibleName() or getattr(control, "text", lambda: "")() or control.objectName()
                failures.append(f"{name!r}: x={origin.x()}, width={control.width()}, ancestor={ancestor.metaObject().className()} clip={clip.width()}")
                break
            if ancestor is window:
                break
            ancestor = ancestor.parentWidget()
    assert tested, f"{label}: no visible interactive controls were tested"
    assert not failures, f"{label}: horizontal clipping\n" + "\n".join(failures[:12])
    return tested


def assert_toolbar_layout(window, label):
    controls = [widget for widget in window.toolbar.findChildren(QWidget, options=Qt.FindDirectChildrenOnly)
                if widget.isVisibleTo(window.toolbar)]
    for index, control in enumerate(controls):
        for other in controls[index + 1:]:
            overlap = control.geometry().intersected(other.geometry())
            assert overlap.width() <= 2 or overlap.height() <= 2, (
                label, "Overlapping toolbar siblings", control.objectName(), other.objectName(), overlap)
        if isinstance(control, QAbstractButton) and control.text():
            text_width = control.fontMetrics().horizontalAdvance(control.text().replace("&", ""))
            assert text_width <= control.width() - 10, (
                label, "Toolbar button text does not fit", control.text(), text_width, control.width())


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--screenshots", action="store_true")
    args = parser.parse_args(argv)
    # Delay the app import so test discovery does not create a real application.
    from design_lab.app import LabWindow

    app = QApplication.instance() or QApplication([])
    app.setStyle("Fusion")
    state = LabState(motion=False)
    window = LabWindow(state=state)
    assert QFontDatabase.families(), "The rendering matrix requires installed fonts"
    assert QFontMetrics(window.font()).inFontUcs4(ord("Д")), "Russian previews require a Cyrillic font"
    window.show()
    settle(app)
    output = Path(__file__).resolve().parent / "previews"
    if args.screenshots:
        output.mkdir(parents=True, exist_ok=True)
    checks = 0
    matrix_failures = []
    try:
        for concept in THEMES:
            window.set_concept(concept)
            assert window.concept == concept
            for size in ((1280, 900), (800, 600)):
                for page in PAGE_TITLES:
                    window.resize(*size)
                    window.navigate(page)
                    settle(app)
                    assert window.current_page == page, (concept, page)
                    assert window.width() <= size[0] and window.height() <= size[1], (
                        concept, page, size, window.size(), window.minimumSize())
                    try:
                        checks += assert_horizontal_bounds(window, window, f"{concept}/{page}/{size}")
                        assert_toolbar_layout(window, f"{concept}/{page}/{size}")
                    except AssertionError as exc:
                        matrix_failures.append(str(exc))
                    if args.screenshots and (size[0] == 1280 or page == "stream"):
                        suffix = "-compact" if size[0] == 800 else ""
                        path = output / f"{concept}-{page}{suffix}.png"
                        assert window.grab().save(str(path)), path

        # Empty, stopped, active and error fixtures must all produce usable pages.
        for concept in THEMES:
            window.set_concept(concept)
            window.resize(1280, 900)
            for scenario in ("live", "stopped", "error", "empty"):
                state.set_scenario(scenario)
                window.sync_scenario()
                window.navigate("stream")
                settle(app)
                assert state.running == (scenario in ("live", "error"))
                assert_horizontal_bounds(window, window, f"{concept}/stream/{scenario}")
                assert_toolbar_layout(window, f"{concept}/stream/{scenario}")
                assert not window.grab().isNull(), (concept, scenario)
        state.set_scenario("live")
        window.sync_scenario()

        window.navigate("viewers")
        settle(app)
        original_count = len(state.viewer_items())
        add_viewer = next(control for control in window.view.findChildren(QAbstractButton)
                          if control.accessibleName() == "Добавить зрителя")
        QTest.mouseClick(add_viewer, Qt.LeftButton)
        settle(app)
        assert len(state.viewer_items()) == original_count + 1
        assert state.dirty("viewers")
        assert state.get("viewers", "id") == state.selected_viewer
        window.reset_current()
        settle(app)
        assert len(state.viewer_items()) == original_count
        assert not state.dirty("viewers")

        # Edit an actual Qt control, switch pages and visual concepts, then return.
        window.resize(1280, 900)
        window.navigate("behavior")
        settle(app)
        editors = [editor for editor in window.view.findChildren(ScrollPlainTextEdit)
                   if editor.accessibleName() == "Основная инструкция"
                   and editor.isVisibleTo(window.view) and not editor.isReadOnly()]
        assert editors, "Behavior page must expose its editable prompt"
        editor = editors[0]
        editor.setFocus()
        editor.selectAll()
        QTest.keyClicks(editor, "Demo draft retained across concepts")
        settle(app)
        assert state.get("behavior", "prompt") == "Demo draft retained across concepts"

        # Qt signal exceptions normally reach excepthook without failing the test.
        # Capture them while previous views and their fade effects are replaced.
        motion_errors = []
        previous_hook = sys.excepthook
        sys.excepthook = lambda kind, value, trace: motion_errors.append(f"{kind.__name__}: {value}")
        try:
            state.motion = True
            for concept in tuple(THEMES) * 2:
                window.set_concept(concept)
                app.processEvents()
            QTest.qWait(260)
            app.processEvents()
            assert not motion_errors, "Rapid animated switching raised: " + "; ".join(motion_errors)
        finally:
            sys.excepthook = previous_hook
            state.motion = False
            window.rebuild(animate=False)
        assert state.dirty("behavior")
        for concept in THEMES:
            window.navigate("history")
            window.set_concept(concept)
            window.navigate("behavior")
            settle(app)
            assert state.get("behavior", "prompt") == "Demo draft retained across concepts"
            assert state.dirty("behavior")
        focusables = [control for control in visible_controls(window.view)
                      if control.isEnabled() and control.focusPolicy() != Qt.NoFocus]
        assert len(focusables) >= 2
        focusables[0].setFocus()
        QTest.keyClick(focusables[0], Qt.Key_Tab)
        settle(app)
        assert app.focusWidget() is not None and app.focusWidget() is not focusables[0], "Tab must move keyboard focus"
        history_button = next(control for control in window.view.nav.findChildren(QAbstractButton)
                              if control.accessibleName() == PAGE_TITLES["history"])
        history_button.setFocus()
        QTest.keyClick(history_button, Qt.Key_Space)
        settle(app)
        assert window.current_page == "history", "Space must activate a focused navigation button"
        assert state.get("behavior", "prompt") == "Demo draft retained across concepts"

        # Close modal as well as modeless comparison implementations deterministically.
        comparison_seen = []
        def close_comparison():
            for top in app.topLevelWidgets():
                if isinstance(top, QDialog):
                    if top.isVisible():
                        comparison_seen.append(top.windowTitle())
                    top.close()
        QTimer.singleShot(100, close_comparison)
        dialog = window.show_compare()
        settle(app)
        comparison_seen.extend(top.windowTitle() for top in app.topLevelWidgets()
                               if isinstance(top, QDialog) and top.isVisible())
        assert comparison_seen, "Comparison action must display a dialog"
        if isinstance(dialog, QDialog):
            dialog.close()
        close_comparison()
    finally:
        window.close()
        app.processEvents()
    assert not matrix_failures, "\n\n".join(matrix_failures)
    print(f"Concept lab: 4 concepts x 9 pages x 2 sizes; {checks} visible control bounds checked. 16 scenario renders, toolbar fit, drafts, keyboard, comparison and 8 animated switches passed.")
    if args.screenshots:
        print(f"Screenshots: {output}")


if __name__ == "__main__":
    main()
