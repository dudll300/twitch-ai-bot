"""Session-bound reads and isolated user actions. No real data or services."""
import os
from pathlib import Path
import sys
import tempfile
from threading import Event, current_thread, main_thread
from time import monotonic
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from PySide6.QtCore import QSize, QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

import gui
from message_history import MessageHistory
from testing import Credentials, Model


def wait_for(predicate):
    deadline = monotonic() + 3
    while not predicate() and monotonic() < deadline:
        QTest.qWait(10)
    assert predicate()


def active(window):
    return [t for t in window.findChildren(QTimer) if t.isActive()]


def check(window):
    dashboard, history, safety = window.dashboard, window.history_page, window.safety_page
    periodic = [page.session_refresh for page in (dashboard, history, safety)]
    for timer in periodic:
        timer.setInterval(160)
    reads = []
    original = MessageHistory._read

    def counted(store, *args, **kwargs):
        reads.append((store, current_thread()))
        return original(store, *args, **kwargs)

    with (patch.object(MessageHistory, "_read", counted),
          patch.object(safety.store, "snapshot", wraps=safety.store.snapshot) as snapshots):
        window.show()
        window._navigate(gui.PAGE_ACTIVITY)
        QTest.qWait(450)
        assert active(window) == [window.orbit_header._twinkle_timer]
        assert not reads and not snapshots.called
        window.hide()
        assert not active(window)
        window.show()
        window.animations_control.setChecked(False)
        assert not active(window)
        window._set_running(True)
        assert not any(timer.isActive() for timer in periodic), "No session yet"
        window._runtime.session = "studio_fixture"
        window._runtime.process = "starting"
        window._refresh_workspace()
        for index, timer, store in (
            (gui.PAGE_ACTIVITY, dashboard.session_refresh, dashboard.store),
            (gui.PAGE_HISTORY, history.session_refresh, history.store),
            (gui.PAGE_SAFETY, safety.session_refresh, safety.journal),
        ):
            window._navigate(index)
            assert [t for t in periodic if t.isActive()] == [timer]
            wait_for(lambda: sum(source is store for source, _ in reads) >= (4 if store is dashboard.store else 2))
            assert all(source is store and thread is not main_thread() for source, thread in reads)
            window.hide()
            assert not active(window)
            reads.clear()
            snapshots.reset_mock()
            QTest.qWait(320)
            assert not reads and not snapshots.called
            window.show()
            wait_for(lambda: not any(page._loading for page in (dashboard, history, safety)))
            assert reads and all(source is store for source, _ in reads)
            reads.clear()

        window._set_running(False)  # Keep the last session ID for reading after stop.
        for index in (gui.PAGE_ACTIVITY, gui.PAGE_SAFETY, gui.PAGE_HISTORY):
            window._navigate(index)
            wait_for(lambda: not active(window))
            reads.clear()
            snapshots.reset_mock()
            QTest.qWait(320)
            assert not reads and not snapshots.called

        # Simulate the empty page arriving before a cancelled detail, even
        # when both completions are already queued on the UI side.
        history._request("detail", record_id="obsolete")
        token = history._tokens["detail"]
        assert history._poll.isActive() and history._poll.interval() == 16
        history.refresh()
        history._events.put(("page", history._tokens["page"], {"rows": [], "more": False}, ""))
        history._events.put(("detail", token, None, "obsolete error"))
        history._drain()
        assert not history._poll.isActive() and history._poll.interval() == 100
        assert history.error.text() != "obsolete error"
        history.search.setText("fixture")
        window._navigate(gui.PAGE_TESTING)
        assert not active(window)

    # A user-initiated worker is independent of page visibility.
    entered, release = Event(), Event()
    def catalog(_auth):
        entered.set()
        release.wait(3)
        return (Model("fixture/model"),)

    control = window.model_catalog
    with (patch.object(control, "get_credentials", return_value=Credentials("https://example.invalid", "fixture")),
          patch("model_catalog_gui.fetch_models", catalog)):
        try:
            window._navigate(gui.PAGE_CONNECTION)
            control.refresh()
            wait_for(entered.is_set)
            window._navigate(gui.PAGE_BEHAVIOR)
            assert control._busy and active(window) == [control._timer]
            release.set()
            wait_for(lambda: not control._busy)
            assert not active(window)
            assert control.combo.itemData(0) == "fixture/model"
        finally:
            release.set()
    window.close()
    assert not active(window)


def main():
    app = QApplication([])
    app.setStyle("Fusion")
    with (tempfile.TemporaryDirectory() as path,
          patch.object(gui, "data_dir", return_value=Path(path)),
          patch.object(gui, "available_screen_size", return_value=QSize(1920, 1080)),
          patch("urllib.request.urlopen", side_effect=AssertionError("Offline fixture"))):
        check(gui.MainWindow())
    print("Studio idle checks passed: visibility, sessions, late reads, cancellation and pending work.")


if __name__ == "__main__":
    main()
