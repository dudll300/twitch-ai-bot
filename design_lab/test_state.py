"""Pure Python checks for concept-lab state; no Qt or external services."""

from copy import deepcopy
import unittest

try:
    from .state import CHAT, HISTORY, NOTES, PAGE_TITLES, VIEWERS, LabState
except ImportError:  # Also support: python design_lab/test_state.py
    from state import CHAT, HISTORY, NOTES, PAGE_TITLES, VIEWERS, LabState


class LabStateTests(unittest.TestCase):
    def test_defaults_and_isolation(self):
        first, second = LabState(), LabState()
        self.assertEqual(len(PAGE_TITLES), 9)
        self.assertTrue(first.running)
        self.assertEqual(first.scenario, "live")
        self.assertEqual(first.get("behavior", "max_length"), 260)
        self.assertEqual(first.get("behavior", "context"), 12)
        self.assertEqual(first.get("autonomy", "mode"), "preview")
        note = deepcopy(first.get("knowledge", "note"))
        note["title"] = "Черновик"
        first.edit("knowledge", "note", note)
        self.assertNotEqual(first.saved["knowledge"]["note"]["title"], "Черновик")
        self.assertNotEqual(first.values["knowledge"]["note"]["title"], "Черновик")
        self.assertNotEqual(second.get("knowledge", "note")["title"], "Черновик")
        self.assertNotEqual(NOTES[0]["title"], "Черновик")

    def test_startup_save_requires_restart_and_does_not_apply_other_drafts(self):
        state = LabState()
        old_prompt = state.values["behavior"]["prompt"]
        state.edit("behavior", "prompt", "Новые инструкции")
        state.edit("settings", "channel", "another_demo")
        self.assertTrue(state.dirty("behavior"))
        result = state.save("behavior")
        self.assertIn("до перезапуска", result)
        self.assertFalse(state.dirty("behavior"))
        self.assertEqual(state.values["behavior"]["prompt"], old_prompt)
        self.assertEqual(state.pending_restart, {"behavior"})
        state.restart()
        self.assertEqual(state.values["behavior"]["prompt"], "Новые инструкции")
        self.assertEqual(state.values["settings"]["channel"], "studio_demo")
        self.assertTrue(state.dirty("settings"))
        self.assertEqual(state.pending_restart, set())

    def test_live_save_is_section_local(self):
        state = LabState()
        state.edit("autonomy", "enabled", False)
        state.edit("behavior", "context", 4)
        self.assertIn("применено", state.save("autonomy"))
        self.assertFalse(state.values["autonomy"]["enabled"])
        self.assertEqual(state.values["behavior"]["context"], 12)
        self.assertTrue(state.dirty("behavior"))
        self.assertEqual(state.pending_restart, set())

    def test_reset_keeps_saved_pending_changes(self):
        state = LabState()
        state.edit("settings", "model", "Demo Fast")
        state.save("settings")
        state.edit("settings", "model", "Unsaved Demo")
        state.reset("settings")
        self.assertEqual(state.get("settings", "model"), "Demo Fast")
        self.assertEqual(state.values["settings"]["model"], "Demo Balanced")
        self.assertFalse(state.dirty("settings"))
        self.assertEqual(state.pending_restart, {"settings"})

    def test_saving_active_values_clears_only_that_pending_page(self):
        state = LabState()
        for page, key, value in (("settings", "model", "Demo Fast"), ("behavior", "context", 6)):
            state.edit(page, key, value)
            state.save(page)
        state.edit("settings", "model", "Demo Balanced")
        state.save("settings")
        self.assertEqual(state.pending_restart, {"behavior"})

    def test_stop_save_and_start(self):
        state = LabState()
        self.assertIn("остановлена", state.toggle_running())
        self.assertFalse(state.running)
        self.assertEqual(state.scenario, "stopped")
        state.edit("viewers", "prompt", "Новая демо-инструкция")
        self.assertIn("следующего", state.save("viewers"))
        self.assertEqual(state.pending_restart, set())
        state.toggle_running()
        self.assertTrue(state.running)
        self.assertEqual(state.values["viewers"]["prompt"], "Новая демо-инструкция")

    def test_scenarios_and_invalid_input(self):
        state = LabState()
        for scenario, running in (("error", True), ("empty", False), ("stopped", False), ("live", True)):
            self.assertIn("Демо", state.set_scenario(scenario))
            self.assertEqual(state.scenario, scenario)
            self.assertEqual(state.running, running)
        with self.assertRaises(ValueError):
            state.set_scenario("real")
        self.assertEqual(state.scenario, "live")
        with self.assertRaises(ValueError):
            LabState(scenario="real")
        with self.assertRaises(KeyError):
            state.edit("missing", "key", "value")
        self.assertEqual(state.get("missing", "key", "fallback"), "fallback")

    def test_simulated_test_is_deterministic_and_does_not_mutate_state(self):
        state = LabState()
        before = deepcopy(state.__dict__)
        result = state.simulated_test("Как пройти уровень?", "Ника")
        self.assertEqual(result, state.simulated_test("Как пройти уровень?", "Ника"))
        self.assertIn("Демо-ответ", result)
        self.assertIn("Ника", result)
        self.assertIn("публикации в Twitch не было", result)
        self.assertEqual(state.__dict__, before)
        self.assertIn("введите вопрос", state.simulated_test(" \n "))
        state.set_scenario("error")
        self.assertIn("сетевой запрос не выполнялся", state.simulated_test("Вопрос"))

    def test_fixture_identifiers_and_safe_defaults(self):
        self.assertTrue(CHAT and HISTORY)
        self.assertIn("nika", {row["id"] for row in VIEWERS})
        self.assertIn("lore", {row["id"] for row in NOTES})
        self.assertEqual(LabState().get("settings", "channel"), "studio_demo")
        self.assertEqual(len({row["id"] for row in HISTORY}), len(HISTORY))

    def test_viewer_selection_retains_entity_drafts_and_save_respects_restart(self):
        state = LabState()
        state.select_viewer("max")
        self.assertFalse(state.dirty("viewers"))
        state.select_viewer("nika")
        state.edit("viewers", "prompt", "Черновик Ники")
        state.select_viewer("max")
        state.edit("viewers", "prompt", "Черновик Макса")
        state.select_viewer("nika")
        self.assertEqual(state.get("viewers", "prompt"), "Черновик Ники")
        state.save("viewers")
        self.assertNotEqual(state.values["viewers"]["items"]["nika"]["prompt"], "Черновик Ники")
        state.restart()
        self.assertEqual(state.values["viewers"]["items"]["max"]["prompt"], "Черновик Макса")
        state.select_viewer("max")
        state.edit("viewers", "prompt", "Не сохранять")
        state.reset("viewers")
        self.assertEqual(state.get("viewers", "prompt"), "Черновик Макса")

    def test_note_selection_new_delete_undo_and_reset(self):
        state = LabState()
        original = state.note_items()
        note = state.get("knowledge", "note").copy()
        note["title"] = "Черновик лора"
        state.edit("knowledge", "note", note)
        state.select_note("tea")
        state.select_note("lore")
        self.assertEqual(state.get("knowledge", "note")["title"], "Черновик лора")
        state.new_note()
        new_id = state.selected_note
        self.assertEqual(len(state.note_items()), len(original) + 1)
        state.delete_note(new_id)
        state.undo_delete_note()
        self.assertEqual(state.selected_note, new_id)
        state.save("knowledge")
        state.delete_note("lore")
        state.reset("knowledge")
        self.assertIn("lore", {row["id"] for row in state.note_items()})
        self.assertFalse(state.dirty("knowledge"))

    def test_delete_all_viewers_and_restore_without_changing_saved(self):
        state = LabState()
        original = state.viewer_items()
        for row in original:
            state.delete_viewer(row["id"])
        self.assertEqual(state.viewer_items(), [])
        self.assertEqual(state.selected_viewer, "")
        self.assertEqual(state.get("viewers", "prompt", ""), "")
        state.undo_delete_viewer()
        self.assertEqual(len(state.viewer_items()), 1)
        state.reset("viewers")
        self.assertEqual(state.viewer_items(), original)
        self.assertFalse(state.dirty("viewers"))

    def test_new_viewer_is_a_selected_draft_and_can_be_reset(self):
        state = LabState()
        original = state.viewer_items()
        state.new_viewer()
        created = state.selected_viewer
        self.assertNotIn(created, {row["id"] for row in original})
        self.assertEqual(len(state.viewer_items()), len(original) + 1)
        self.assertEqual(state.get("viewers", "id"), created)
        state.edit("viewers", "login", "another_fictional_demo")
        state.select_viewer("nika")
        state.select_viewer(created)
        self.assertEqual(state.get("viewers", "login"), "another_fictional_demo")
        self.assertTrue(state.dirty("viewers"))
        state.reset("viewers")
        self.assertEqual(state.viewer_items(), original)
        self.assertFalse(state.dirty("viewers"))


if __name__ == "__main__":
    unittest.main()
