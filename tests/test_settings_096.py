import importlib.util
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from settings import save_settings


class Settings096Tests(unittest.TestCase):
    def test_pair_rolls_back_if_prompt_replace_fails(self):
        import settings
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            env = root / '.env'
            prompt = root / 'prompt.txt'
            env.write_bytes(b'AI_MODEL=old\n')
            prompt.write_bytes(b'old prompt\n')
            replace = settings.os.replace
            def fail_prompt(src, dst):
                if Path(dst) == prompt:
                    raise OSError('injected failure')
                return replace(src, dst)
            with patch('settings.os.replace', side_effect=fail_prompt):
                with self.assertRaises(OSError):
                    save_settings({'AI_MODEL': 'new'}, 'new prompt', root, allow_incomplete=True)
            self.assertEqual(env.read_bytes(), b'AI_MODEL=old\n')
            self.assertEqual(prompt.read_bytes(), b'old prompt\n')

    def test_explicit_recovery_keeps_original_env(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / '.env').write_bytes(b'\xff')
            save_settings({'AI_MODEL': 'new'}, '', root, allow_incomplete=True,
                          sections=('connection',), recover_unreadable=True)
            self.assertEqual((root / '.env.recovery.bak').read_bytes(), b'\xff')
            from configuration import read_config
            self.assertEqual(read_config(root / '.env')['AI_MODEL'], 'new')

    def test_explicit_recovery_keeps_original_prompt(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'prompt.txt').write_bytes(b'\xff')
            save_settings({}, 'replacement', root, sections=('behavior',), recover_unreadable=True)
            self.assertEqual((root / 'prompt.txt.recovery.bak').read_bytes(), b'\xff')
            self.assertEqual((root / 'prompt.txt').read_bytes(), b'replacement\n')


@unittest.skipUnless(importlib.util.find_spec("PySide6"), "GUI tests require PySide6")
class Gui096Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        import gui
        from PySide6.QtWidgets import QMessageBox
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.patches = [patch.object(gui, "data_dir", return_value=self.root),
                        patch.object(gui, "russian_question", return_value=QMessageBox.Discard)]
        for item in self.patches:
            item.start()
        self.window = gui.MainWindow()

    def tearDown(self):
        self.window._set_running(False)
        self.window.close()
        self.app.processEvents()
        for item in reversed(self.patches):
            item.stop()
        self.tmp.cleanup()

    def test_start_keeps_corrupt_prompt_and_explicit_save_backs_it_up(self):
        path = self.root / "prompt.txt"
        path.write_bytes(b"\xff")
        self.assertFalse(self.window._save_all(for_start=True))
        self.assertEqual(path.read_bytes(), b"\xff")
        self.window.prompt.setPlainText(" replacement ")
        self.assertTrue(self.window._save(only=1))
        self.assertEqual((self.root / "prompt.txt.recovery.bak").read_bytes(), b"\xff")
        self.assertEqual(path.read_bytes(), b"replacement\n")
        self.assertEqual(self.window.prompt.toPlainText(), "replacement")
        self.assertNotIn(1, self.window._changed_sections())

    def test_dashboard_shows_confirmed_publish_when_off_pending(self):
        self.window._runtime.auto_known = True
        self.window._runtime.auto_enabled = True
        self.window._runtime.auto_mode = "publish"
        self.window._set_running(True)
        self.window._refresh_workspace()
        text = self.window.dashboard.participation_title.text()
        self.assertIn("Публикация в чат", text)
        self.assertIn("ожидается применение", text)
        self.assertIn("Выключены", self.window.dashboard.participation_hint.text())

    def test_undo_replacement_does_not_discard_intervening_edit(self):
        builder = self.window.prompt_builder
        self.window.prompt.setPlainText("original")
        builder.show_preset()
        builder.apply_draft()
        self.assertTrue(builder.undo_button.isEnabled())
        self.window.prompt.setPlainText("manual edit")
        self.assertFalse(builder.undo_button.isEnabled())
        builder.undo_apply()
        self.assertEqual(self.window.prompt.toPlainText(), "manual edit")

    def test_undo_remains_available_after_save_if_prompt_unchanged(self):
        builder = self.window.prompt_builder
        self.window.prompt.setPlainText("original")
        builder.show_preset()
        builder.apply_draft()
        self.assertTrue(self.window._save(only=1))
        self.assertTrue(builder.undo_button.isEnabled())
        builder.undo_apply()
        self.assertEqual(self.window.prompt.toPlainText(), "original")
        self.assertIn(1, self.window._changed_sections())

    def test_corrupt_env_can_be_repaired_from_connection_page(self):
        env = self.root / ".env"
        env.write_bytes(b"\xff")
        self.assertFalse(self.window._save_all(for_start=True))
        self.assertEqual(env.read_bytes(), b"\xff")
        self.assertTrue(self.window._save(only=0))
        self.assertEqual((self.root / ".env.recovery.bak").read_bytes(), b"\xff")

    def test_unreadable_prompt_at_open_can_be_saved_without_edits(self):
        import gui
        self.window.close()
        (self.root / "prompt.txt").write_bytes(b"\xff")
        self.window = gui.MainWindow()
        self.assertIn(1, self.window._changed_sections())
        self.assertTrue(self.window._save_all())
        self.assertEqual((self.root / "prompt.txt.recovery.bak").read_bytes(), b"\xff")
        self.assertNotIn(1, self.window._changed_sections())

    def test_external_repair_requires_reload_before_start(self):
        import gui
        self.window.close()
        path = self.root / "prompt.txt"
        path.write_bytes(b"\xff")
        self.window = gui.MainWindow()
        path.write_bytes(b"recovered")
        with self.assertRaisesRegex(ValueError, "заново"):
            self.window._validate_startup(for_start=True)
        self.assertEqual(path.read_bytes(), b"recovered")

    def test_second_window_cannot_replace_newer_prompt(self):
        import gui
        other = gui.MainWindow()
        try:
            self.window.prompt.setPlainText("first")
            self.assertTrue(self.window._save(only=1))
            other.prompt.setPlainText("old window")
            self.assertFalse(other._save(only=1))
            self.assertEqual((self.root / "prompt.txt").read_bytes(), b"first\n")
        finally:
            other.close()


if __name__ == '__main__':
    unittest.main()
