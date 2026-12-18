"""Studio workflows and screenshot matrix. No Twitch or provider requests."""
import json
import os
from pathlib import Path
from queue import Queue
import sys
import tempfile
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from PySide6.QtCore import QPoint, QSize
from PySide6.QtGui import QColor, QFont, QFontDatabase, QImage
from PySide6.QtWidgets import QApplication, QFrame, QMessageBox
from PySide6.QtTest import QTest

import gui
from runtime_events import AUTONOMOUS_WAIT_REASONS, UiEventEmitter
from studio_dashboard import AUTO_WAIT_NAMES
from gui_theme import apply_theme, PALETTES
from ui_state import load_ui_state


def check_first_paint(window, theme):
    """Sample actual QSS gradients in the backing store after showing a hidden page."""
    expected = QColor(PALETTES[theme]["panelTop"])
    checked = 0
    for card in window.pages.currentWidget().findChildren(QFrame, "card"):
        offset = QPoint(15, 15)
        if not card.isVisible() or not card.visibleRegion().contains(offset):
            continue
        point = card.mapTo(window, offset)
        image = window.screen().grabWindow(window.winId(), point.x(), point.y(), 1, 1).toImage()
        if image.isNull() and QApplication.platformName() == "offscreen":
            # At fractional DPI Qt's offscreen grab can clip physical pixels at
            # the logical window edge. Sample the same frame without repainting.
            frame = window.backingStore().paintDevice()
            assert isinstance(frame, QImage)
            color = frame.pixelColor(point * frame.devicePixelRatioF())
        else:
            assert not image.isNull()
            color = image.pixelColor(0, 0)
        assert max(abs(a - b) for a, b in zip(color.getRgb(), expected.getRgb())) <= 22, (
            window.pages.currentIndex(), point, theme, color.name(), expected.name())
        checked += 1
    assert checked, ("No visible card to verify", window.pages.currentIndex())


def main():
    def luminance(color):
        channels = [int(color[i:i + 2], 16) / 255 for i in (1, 3, 5)]
        linear = [n / 12.92 if n <= .04045 else ((n + .055) / 1.055) ** 2.4 for n in channels]
        return sum(weight * channel for weight, channel in zip((.2126, .7152, .0722), linear))
    for theme, colors in PALETTES.items():
        pairs = [(colors[fg], colors[bg]) for fg in ("text", "muted") for bg in ("bg", "surface", "input", "raised")]
        pairs += [(colors["success"], colors["successbg"]), (colors["error"], colors["errorbg"]),
                  (colors["primaryText"], colors["primary"])]
        for foreground, background in pairs:
            levels = sorted((luminance(foreground), luminance(background)))
            assert (levels[1] + .05) / (levels[0] + .05) >= 4.5, (theme, foreground, background)
    app = QApplication([])
    app.setStyle("Fusion")
    for name in ("segoeui.ttf", "seguisb.ttf"):
        font = Path("C:/Windows/Fonts") / name
        if font.exists():
            QFontDatabase.addApplicationFont(str(font))
    app.setFont(QFont("Segoe UI", 10))
    shots = Path("build/windows-studio-review")
    if "--screenshots" in sys.argv:
        shots.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        with patch.object(gui, "data_dir", return_value=root), patch.object(gui, "available_screen_size", return_value=QSize(1920, 1080)), patch("urllib.request.urlopen", side_effect=AssertionError("No API calls in UI fixtures")):
            window = gui.MainWindow()
            window.show()
            QTest.qWait(50)
            assert window.pages.currentIndex() == gui.PAGE_SETUP
            window._setup_move(1)
            assert load_ui_state(root)["setup_step"] == 1
            window._finish_setup()
            assert window.pages.currentIndex() == gui.PAGE_ACTIVITY
            assert load_ui_state(root)["setup_done"]
            window.channel.setText("demo_channel")
            window.bot_name.setText("demo_bot")
            window.client_id.setText("demo_client")
            window.api_key.setText("demo-key")
            window.prompt.setPlainText("Отвечай кратко и по делу.")
            assert window._save()
            window._active_values = dict(window._saved_values)
            window._active_revision = window._startup_revision
            window._set_running(True)
            lines = []
            emitter = UiEventEmitter("studio-fixture", lines.append)
            emitter.emit("lifecycle", state="starting", channel="demo_channel", model=window.model.currentText(), reward="Вопрос ИИ")
            emitter.emit("eventsub", state="ready")
            for line in lines:
                window._append_log(line)
            assert window.status.property("state") != "running"
            emitter.emit("chat", state="ready")
            window._append_log(lines[-1])
            assert window.status.property("state") == "running"
            before_env = (root / ".env").read_bytes()
            before_profiles = (root / "profiles.json").read_bytes()
            window.prompt.setPlainText("Черновик во время эфира")
            assert window.prompt.isEnabled()
            assert window._save_section(gui.PAGE_BEHAVIOR)
            assert (root / ".env").read_bytes() == before_env
            assert (root / "profiles.json").read_bytes() == before_profiles
            assert window._pending_restart
            for size in (QSize(800, 480), QSize(1240, 860)):
                window.resize(size)
                app.processEvents()
                assert window.size() == size
                assert window.restart_button.isVisible() and window.stop_button.isVisible()
                for widget in (window.brand_label, window.restart_button, window.stop_button):
                    assert window.rect().contains(widget.mapTo(window, widget.rect().bottomRight()))
                assert window.brand_label.width() >= window.brand_label.fontMetrics().horizontalAdvance(gui.app_title())
            window.autonomous_page.autonomous_prompt.setPlainText("Самостоятельный черновик")
            with patch.object(gui, "russian_question", return_value=QMessageBox.Cancel) as question:
                window.close()
                assert question.called and window.isVisible()
            window._revert_section(gui.PAGE_AUTONOMOUS)
            assert not window.autonomous_page.dirty
            page = window.testing_page
            old_queue = page._events
            page._testing_busy = True
            page.cancel_operation()
            old_queue.put(("result", None))
            page._poll()
            assert not page._testing_busy and page._events is not old_queue
            builder = window.prompt_builder
            old_queue = builder._events
            builder._busy = True
            builder.cancel_generation()
            old_queue.put((None, "Late result", ""))
            builder._poll()
            assert not builder._busy and builder._events is not old_queue
            emitter.emit("chat", state="disconnected")
            window._append_log(lines[-1])
            assert window.status.property("state") == "error"
            window._on_finished(1, window.process.ExitStatus.CrashExit)
            assert window.status.property("state") == "error"
            # Populated deterministic fixtures make visual review meaningful.
            editor = window.profiles_editor
            editor.add_profile()
            editor.login.setText("demo_viewer")
            editor.prompt.setPlainText("Обращайся дружелюбно, отвечай по существу.")
            assert window._save_section(gui.PAGE_VIEWERS)
            context = window.local_context_page
            context.add_card()
            context.name.setText("Турбокот")
            context.meaning.setPlainText("Шутливое название очень быстрого прохождения игры.")
            assert window._save_section(gui.PAGE_LOCAL_CONTEXT)
            window._active_values = dict(window._saved_values)
            window._active_revision = window._startup_revision
            window._pending_restart = False
            window._set_running(True)
            emitter.emit("chat", state="ready")
            window._append_log(lines[-1])
            emitter.emit("eventsub", state="ready")
            window._append_log(lines[-1])
            emitter.emit("ai", state="success", model=window.model.currentText())
            window._append_log(lines[-1])
            emitter.emit("settings", section="autonomous", version=window.autonomous_page.revision)
            window._append_log(lines[-1])
            emitter.emit("settings", section="safety", version=window.safety_page.applied.version)
            window._append_log(lines[-1])
            emitter.emit("settings", section="context", version=window.local_context_page.saved.revision)
            window._append_log(lines[-1])
            emitter.emit("autonomous", enabled=False, mode="preview", requests_used=2, requests_limit=30,
                         replies_used=1, replies_limit=8, last_status="silent", last_reason="no_reason",
                         wait_reason="disabled")
            window._append_log(lines[-1])
            # Verify honest live-apply footer states across all three live sections.
            for page_idx in (gui.PAGE_AUTONOMOUS, gui.PAGE_SAFETY, gui.PAGE_LOCAL_CONTEXT):
                window._navigate(page_idx)
                assert window.save_hint.text() == "Используется ботом", (page_idx, window.save_hint.text())
            # Dashboard quick mode toggle preserves unsaved autonomous drafts and rolls back on write error.
            window._navigate(gui.PAGE_ACTIVITY)
            assert "AI-запросы за час: 2 / 30" in window.dashboard.participation_quota.text()
            assert "Последнее решение: промолчал · нет повода" in window.dashboard.participation_quota.text()
            assert "Режим выключен" in window.dashboard.participation_quota.text()
            assert window.dashboard.states["chat"].isVisible()
            window.autonomous_page.autonomous_prompt.setPlainText("Черновик при переключении с эфира")
            with patch("autonomous_gui.save_settings", side_effect=OSError("disk full")):
                window.dashboard.auto_mode_control.setCurrentIndex(window.dashboard.auto_mode_control.findData("preview"))
            assert window.dashboard.auto_mode_control.currentData() == "off"
            assert not window.autonomous_page.saved.enabled
            assert window.autonomous_page.autonomous_prompt.toPlainText() == "Черновик при переключении с эфира"
            window.dashboard.auto_mode_control.setCurrentIndex(window.dashboard.auto_mode_control.findData("preview"))
            assert not window.notice.isVisible()
            assert window.autonomous_page.saved.enabled and window.autonomous_page.saved.mode == "preview"
            assert window.autonomous_page.autonomous_prompt.toPlainText() == "Черновик при переключении с эфира"
            window._navigate(gui.PAGE_AUTONOMOUS)
            assert window.save_hint.text() == "Черновик"
            window._revert_section(gui.PAGE_AUTONOMOUS)
            assert window.save_hint.text() == "Сохранено · ожидается применение", window.save_hint.text()
            emitter.emit("settings", section="autonomous", version=window.autonomous_page.revision)
            window._append_log(lines[-1])
            assert window.save_hint.text() == "Используется ботом", window.save_hint.text()
            window.dashboard.auto_mode_control.setCurrentIndex(window.dashboard.auto_mode_control.findData("off"))
            emitter.emit("settings", section="autonomous", version=window.autonomous_page.revision)
            window._append_log(lines[-1])
            window.autonomous_page.push_event({"time": "23:30:10", "status": "silent", "action": "silent", "reason": "no_reason"})
            assert window.autonomous_page.entries_list.count() == 1
            window.autonomous_page.clear_events()
            assert window.autonomous_page.entries_list.count() == 0
            window._navigate(gui.PAGE_ACTIVITY)
            for phase, size in (("queued", 1), ("started", 0), ("finished", 0)):
                emitter.emit("queue", phase=phase, size=size)
                window._append_log(lines[-1])
            emitter.emit("reply", state="sent", record_id="fixture")
            window._append_log(lines[-1])
            window.dashboard.store.session = window._runtime.session
            window.dashboard.store.add("reward", "sent", viewer="demo_viewer", question="Как пройти этот момент?", answer="Попробуй дождаться паузы после атаки и зайти сбоку.", sent_text="@demo_viewer попробуй дождаться паузы после атаки и зайти сбоку.")
            # A read started on navigation can still contain the empty session.
            window.dashboard._cancel_read()
            window.dashboard.refresh()
            for _ in range(100):
                if window.dashboard.conversation.count():
                    break
                QTest.qWait(20)
            assert window.dashboard.conversation.count() == 2
            emitter.emit("autonomous", enabled=True, wait_reason="min_authors")
            window._append_log(lines[-1])
            assert "Реплики: 1/8 · Ждёт других авторов" in window.dashboard.participation_quota.text()
            assert "Последнее решение: промолчал · нет повода" in window.dashboard.participation_quota.text()
            for theme in ("light", "dark"):
                window.theme_control.setCurrentIndex(window.theme_control.findData(theme))
                for size_name, size in (("wide", QSize(1240, 860)), ("compact", QSize(800, 480))):
                    window.resize(size)
                    for index in range(len(gui.PAGES)):
                        window._navigate(index)
                        assert window.pages.widget(index).isVisible()
                        app.processEvents()
                        check_first_paint(window, theme)
                        if index == gui.PAGE_ACTIVITY and size_name == "wide":
                            dashboard = window.dashboard
                            viewport = dashboard.scroll.viewport()
                            quota = dashboard.participation_quota
                            assert AUTO_WAIT_NAMES.keys() == AUTONOMOUS_WAIT_REASONS
                            assert "Ждёт других авторов" in quota.text().splitlines()[0]
                            for reason in AUTO_WAIT_NAMES.values():
                                line = quota.text().splitlines()[0].replace("Ждёт других авторов", reason)
                                assert quota.fontMetrics().horizontalAdvance(line) <= quota.width(), (theme, line, quota.width())
                            for control in (dashboard.conversation, dashboard.auto_mode_control, dashboard.participation_quota):
                                bounds = control.rect().translated(control.mapTo(viewport, QPoint()))
                                assert control.isVisible() and viewport.rect().contains(bounds), (theme, bounds, viewport.rect())
                        assert window.width() <= size.width(), (theme, size_name, index, window.width())
                        assert window.height() <= size.height(), (theme, size_name, index, window.height())
                        if size_name == "compact":
                            assert not window._side_scroll.verticalScrollBar().isVisible(), (theme, index, "Compact rail overflowed")
                        for action in (window.start_button, window.stop_button, window.restart_button):
                            if action.isVisible():
                                assert action.geometry().right() <= action.parentWidget().width()
                        if "--screenshots" in sys.argv:
                            QTest.qWait(750)
                            window.grab().save(str(shots / f"{theme}-{size_name}-{index}.png"))
            with patch.object(gui, "russian_question", return_value=QMessageBox.Discard):
                window.close()
            # Closing is nonblocking; allow read-only daemon queries to release
            # their Windows file handles before fixture cleanup.
            QTest.qWait(250)
    app.quit()
    print("Windows studio works: onboarding, active settings, live drafts, close protection, cancellation, themes and compact layout.")


if __name__ == "__main__":
    main()
