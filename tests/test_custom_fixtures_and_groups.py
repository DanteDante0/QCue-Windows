"""Tests for custom DMX fixture profiles (RGB w/o dimmer + Strobe/Sound) and Groups panel."""

import os
import tempfile
import unittest
from pathlib import Path

from core.artnet import ArtNetEngine
from core.show_model import PatchedFixture, Show, load_show, save_show


class CustomFixturesAndGroupsTests(unittest.TestCase):
    def test_custom_rgb_no_dimmer_plus_strobe_and_sound_dmx(self) -> None:
        custom_profile = {
            "id": "par_rgb_strobe_sound_5ch",
            "name": "RGB + Strobe + Sound (5ch)",
            "footprint": 5,
            "virtual_dimmer": True,
            "channels": [
                {"offset": 0, "role": "red", "label": "Red", "default": 0},
                {"offset": 1, "role": "green", "label": "Green", "default": 0},
                {"offset": 2, "role": "blue", "label": "Blue", "default": 0},
                {"offset": 3, "role": "strobe", "label": "Strobe", "default": 0},
                {"offset": 4, "role": "sound_mode", "label": "Sound Mode", "default": 0},
            ],
        }

        show = Show()
        show.custom_profiles.append(custom_profile)
        show.patch = [
            PatchedFixture(
                channel_num=1,
                label="Dance Floor Par",
                profile_id="par_rgb_strobe_sound_5ch",
                universe=0,
                dmx_address=10,
            )
        ]

        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "custom.cueshow"
            save_show(show, p)
            loaded = load_show(p)

        artnet = ArtNetEngine(enable_socket=False)
        artnet.configure_from_show(loaded)
        artnet.trigger_light_cue(
            "c1",
            {
                "1": {
                    "dimmer": 128,
                    "rgbwauv": [255, 100, 0],
                    "raw_channels": {"3": 180, "4": 220},
                }
            },
            fade_time_ms=0,
            now_ns=1_000_000_000,
        )
        artnet.evaluate_frame(now_ns=1_000_000_000)
        dmx = artnet.get_universe_snapshot(0)

        # Addr 10..14 -> indices 9..13
        # RGB scaled by virtual dimmer (~128/255), Strobe & Sound Mode unscaled!
        self.assertEqual(dmx[9], 128)
        self.assertEqual(dmx[10], 50)
        self.assertEqual(dmx[11], 0)
        self.assertEqual(dmx[12], 180)
        self.assertEqual(dmx[13], 220)

        # Dimmer-only panic fades RGB to 0 while keeping Strobe/Sound untouched
        artnet.panic_fade(duration_ms=100, now_ns=2_000_000_000)
        artnet.evaluate_frame(now_ns=2_200_000_000)
        black = artnet.get_universe_snapshot(0)
        self.assertEqual((black[9], black[10], black[11]), (0, 0, 0))
        self.assertEqual((black[12], black[13]), (180, 220))

    def test_fixture_editor_dialog_extra_sliders_and_groups_panel_ui(self) -> None:
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication
        from ui.light_inspector import FixtureProfileEditorDialog
        from ui.main_window import ShowCueMainWindow

        _app = QApplication.instance() or QApplication([])

        dlg = FixtureProfileEditorDialog()
        dlg.name_edit.setText("Party Bar 5ch")
        # Default template is RGB (No Dimmer - 3ch); switch to RGB + Strobe + Sound Mode (5ch)
        idx = dlg.template_combo.findText("RGB + Strobe + Sound Mode (5ch)")
        dlg.template_combo.setCurrentIndex(idx)
        dlg._apply_template()
        prof = dlg.build_profile()
        self.assertEqual(prof["footprint"], 5)
        self.assertFalse(prof["virtual_dimmer"])
        self.assertEqual([c["role"] for c in prof["channels"]], ["red", "green", "blue", "strobe", "sound_mode"])

        win = ShowCueMainWindow(safe_mode=True, start_artnet=False)
        li = win.light_inspector
        li._artnet.register_profile(prof, persist=False)
        li._refresh_profile_combo(select_id=prof["id"])
        li._add_patched_fixture()

        # Select newly added fixture (last row) -> extra sliders for Ch+4 Strobe and Ch+5 Sound Mode appear
        last_row = li.patch_table.rowCount() - 1
        li.patch_table.selectRow(last_row)
        self.assertIn(3, li._extra_sliders)
        self.assertIn(4, li._extra_sliders)

        # Assign new fixture to existing group, verify membership list updates
        from core.show_model import FixtureGroup

        win.engine.show.fixture_groups.append(FixtureGroup(id="g-test", name="Front"))
        li._refresh_groups()
        li.groups_list.setCurrentRow(0)
        li._assign_selected_to_group()
        self.assertIn(win.engine.show.patch[-1].channel_num, win.engine.show.fixture_groups[0].channel_nums)

        # 1-click group_checklist toggles fixture membership cleanly
        from PySide6.QtCore import Qt

        self.assertGreater(li.group_checklist.count(), 0)
        first_item = li.group_checklist.item(0)
        fx_id = first_item.data(Qt.UserRole)
        was_checked = first_item.checkState() == Qt.Checked
        first_item.setCheckState(Qt.Unchecked if was_checked else Qt.Checked)
        grp_obj = next(g for g in win.engine.show.fixture_groups if g.id == li.groups_list.currentItem().data(Qt.UserRole))
        if was_checked:
            self.assertNotIn(fx_id, grp_obj.channel_nums)
        else:
            self.assertIn(fx_id, grp_obj.channel_nums)

        # Quick add/remove group buttons on Patch Fixtures tab
        li.patch_table.selectRow(0)
        li.quick_add_grp_btn.click()
        li.quick_rem_grp_btn.click()

        li._select_group_fixtures()
        self.assertGreaterEqual(len(li._selected_channels), 1)
        win.close()

    def test_cue_hotkey_trigger_fires_when_spacebar_armed(self) -> None:
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtCore import Qt
        from PySide6.QtGui import QKeyEvent
        from PySide6.QtWidgets import QApplication
        from core.show_model import CueState, LightCue
        from ui.main_window import ShowCueMainWindow

        _app = QApplication.instance() or QApplication([])
        win = ShowCueMainWindow(safe_mode=True, start_artnet=False)
        lc = LightCue(number="90", name="HotkeyCue", duration_ms=5000, hotkey="9")
        lc2 = LightCue(number="91", name="HotkeyCue2", duration_ms=5000, hotkey="9")
        win.engine.show.cues.insert(0, lc)
        win.engine.show.cues.insert(1, lc2)
        win.cue_model.refresh_all()
        win.cue_table.selectRow(0)
        win.cue_table.setFocus()
        _app.processEvents()
        self.assertTrue(win._is_spacebar_armed())

        # Inline editing in cue table updates both cue and inspector
        from ui.cue_table import COL_DURATION, COL_FOLLOW, COL_POST_WAIT, COL_PRE_WAIT

        for col in (COL_PRE_WAIT, COL_DURATION, COL_POST_WAIT, COL_FOLLOW):
            self.assertTrue(bool(win.cue_model.flags(win.cue_model.index(0, col)) & Qt.ItemIsEditable))
        win.cue_model.setData(win.cue_model.index(0, COL_PRE_WAIT), "1.5", Qt.EditRole)
        win.cue_model.setData(win.cue_model.index(0, COL_DURATION), "00:07:250", Qt.EditRole)
        win.cue_model.setData(win.cue_model.index(0, COL_POST_WAIT), "2.0", Qt.EditRole)
        win.cue_model.setData(win.cue_model.index(0, COL_FOLLOW), "auto_continue", Qt.EditRole)
        self.assertEqual(lc.pre_wait_ms, 1500)
        self.assertEqual(lc.duration_ms, 7250)
        self.assertEqual(lc.post_wait_ms, 2000)
        self.assertEqual(lc.follow_mode, "auto_continue")
        self.assertEqual(win.b_pre_wait.value(), 1500)
        self.assertEqual(win.b_dur.text(), "00:07:250")
        self.assertEqual(win.b_post_wait.value(), 2000)
        self.assertEqual(win.b_follow.currentText(), "auto_continue")

        # Shared hotkey triggers ALL matching cues
        ev = QKeyEvent(QKeyEvent.KeyPress, Qt.Key_9, Qt.NoModifier, "9")
        handled = win.eventFilter(win.cue_table, ev)
        self.assertTrue(handled)
        self.assertEqual(win.engine.get_state(lc.id), CueState.PRE_WAIT)
        self.assertEqual(win.engine.get_state(lc2.id), CueState.RUNNING)
        win.engine.stop_cue(lc.id)
        win.engine.stop_cue(lc2.id)
        win.close()

    def test_patch_label_persistence_inspector_undo_and_20_action_autosave(self) -> None:
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        import tempfile
        from pathlib import Path
        from PySide6.QtWidgets import QApplication
        from core.show_model import FadeCue, autosave_path
        from ui.main_window import ShowCueMainWindow

        _app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as tmp:
            win = ShowCueMainWindow(safe_mode=True, start_artnet=False)
            win._show_path = Path(tmp) / "test_show.cueshow"

            # 1. Add two fixtures, rename the first in patch_table, remove the second -> label must persist
            li = win.light_inspector
            base_count = len(win.engine.show.patch)
            li.label_edit.setText("Spot 1")
            li._add_patched_fixture()
            li.label_edit.setText("Spot 2")
            li._add_patched_fixture()
            self.assertEqual(len(win.engine.show.patch), base_count + 2)

            idx0 = base_count
            idx1 = base_count + 1
            li.patch_table.item(idx0, 1).setText("Hero Front")
            self.assertEqual(win.engine.show.patch[idx0].label, "Hero Front")

            li.patch_table.selectRow(idx1)
            li._remove_selected_fixtures()
            self.assertEqual(len(win.engine.show.patch), base_count + 1)
            self.assertEqual(win.engine.show.patch[idx0].label, "Hero Front")
            self.assertEqual(li.patch_table.item(idx0, 1).text(), "Hero Front")

            # 2. Undo removes -> restores Spot 2; Undo rename -> restores Spot 1
            win.undo_stack.undo()
            self.assertEqual(len(win.engine.show.patch), base_count + 2)
            self.assertEqual(win.engine.show.patch[idx0].label, "Hero Front")
            win.undo_stack.undo()
            self.assertEqual(win.engine.show.patch[idx0].label, "Spot 1")

            # 3. Inspector undo works for FadeCue & Basics edits
            fc = FadeCue(number="50", name="FadeTest", fade_duration_ms=2000, duration_ms=2000)
            win.engine.show.cues.insert(0, fc)
            win.cue_model.refresh_all()
            win.cue_table.selectRow(0)
            _app.processEvents()

            self.assertFalse(win.b_stop_target_btn.isHidden())
            win.b_dur.setText("00:04:500")
            win._apply_basics_to_selected()
            self.assertEqual(fc.fade_duration_ms, 4500)
            win.undo_stack.undo()
            self.assertEqual(win.engine.show.get_cue(fc.id).fade_duration_ms, 2000)
            self.assertEqual(win.b_dur.text(), "00:02:000")

            # 4. Autosave triggers every 20 actions (not timer)
            auto_p = autosave_path(win._show_path)
            if auto_p.exists():
                auto_p.unlink()
            win._actions_since_autosave = 0
            for i in range(20):
                win.b_notes.setText(f"Note {i}")
                win._apply_basics_to_selected(keep_focus=True)
            self.assertTrue(auto_p.exists())
            self.assertEqual(win._actions_since_autosave, 0)
            win.close()

    def test_color_wheel_sync_group_select_dimmer_hide_and_role_reorder(self) -> None:
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication
        from core.show_model import CueState, FixtureGroup, LightCue, PatchedFixture
        from ui.light_inspector import FixtureProfileEditorDialog
        from ui.main_window import ShowCueMainWindow

        _app = QApplication.instance() or QApplication([])
        win = ShowCueMainWindow(safe_mode=True, start_artnet=False)
        li = win.light_inspector

        # Set up 2 RGB fixtures + 1 single-channel dimmer + 1 group containing both RGBs
        win.engine.show.patch = [
            PatchedFixture(channel_num=1, label="RGB 1", profile_id="rgb_par_3ch", universe=1, dmx_address=1),
            PatchedFixture(channel_num=2, label="RGB 2", profile_id="rgb_par_3ch", universe=1, dmx_address=10),
            PatchedFixture(channel_num=3, label="Dim 1", profile_id="generic_dimmer_1ch", universe=1, dmx_address=20),
        ]
        win.engine.show.fixture_groups = [
            FixtureGroup(id="g1", name="Front RGBs", channel_nums=[1, 2]),
        ]
        lc = LightCue(
            number="70",
            name="ColorTest",
            fade_time_ms=0,
            fixture_states={
                "1": {"dimmer": 255, "rgbwauv": [0, 0, 255, 0, 0, 0]},  # pure blue (hue 240)
                "2": {"dimmer": 255, "rgbwauv": [0, 255, 0, 0, 0, 0]},  # pure green (hue 120)
            },
        )
        win.engine.show.cues.insert(0, lc)
        win.artnet.configure_from_show(win.engine.show)
        li.bind_show(win.engine.show)
        li.bind_cue(lc)

        # 1. Selecting fixture 1 vs fixture 2 updates hsv_wheel hue/sat
        li.patch_table.selectRow(0)
        self.assertTrue(li.hsv_wheel.isEnabled())
        self.assertAlmostEqual(li.hsv_wheel._hue, 240.0, delta=2.0)
        li.patch_table.selectRow(1)
        self.assertAlmostEqual(li.hsv_wheel._hue, 120.0, delta=2.0)

        # 2. Selecting single-channel dimmer disables/hides hsv_wheel
        li.patch_table.selectRow(2)
        self.assertFalse(li.hsv_wheel.isEnabled())

        # 3. Clicking the group in groups_list selects ALL group fixtures and hsv_wheel updates all of them
        li.groups_list.setCurrentRow(0)
        li.groups_list.itemClicked.emit(li.groups_list.item(0))
        self.assertEqual(set(li._selected_channels), {1, 2})
        li._on_hsv_picked(0.0, 1.0)  # pure red
        self.assertEqual(lc.fixture_states["1"]["rgbwauv"][:3], [255, 0, 0])
        self.assertEqual(lc.fixture_states["2"]["rgbwauv"][:3], [255, 0, 0])

        # 4. Moving channel roles in FixtureProfileEditorDialog routes color wheel to new offsets
        prof = {
            "id": "test_rgb_reorder",
            "name": "Test RGB Reorder",
            "footprint": 3,
            "virtual_dimmer": True,
            "channels": [
                {"offset": 0, "role": "red", "label": "Red", "default": 0},
                {"offset": 1, "role": "green", "label": "Green", "default": 0},
                {"offset": 2, "role": "blue", "label": "Blue", "default": 0},
            ],
        }
        win.engine.show.patch[0].profile_id = "test_rgb_reorder"
        dlg = FixtureProfileEditorDialog(existing_profile=prof, parent=win)
        dlg.ch_table.setCurrentCell(0, 0)  # red at Ch 1 -> move down to Ch 2
        dlg._move_selected_channel(1)
        updated = dlg.build_profile()
        win.artnet.register_profile(updated, persist=False)
        win.artnet.configure_from_show(win.engine.show)
        win.engine.trigger_out_of_band(lc.id)
        frame = win.artnet.evaluate_frame()
        # Universe 1 (key 1), Ch 2 (index 1) should now carry red=255, Ch 1 (index 0) carries green=0
        self.assertEqual(frame[1][1], 255)
        self.assertEqual(frame[1][0], 0)

        # 5. Export theater plot CSV and JSON backup, then re-import JSON backup
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as tmp:
            csv_p = Path(tmp) / "plot.csv"
            json_p = Path(tmp) / "backup.json"
            li.export_patch_plot_csv(csv_p)
            li.export_patch_and_groups(json_p)
            csv_text = csv_p.read_text(encoding="utf-8")
            self.assertIn("DMX Start", csv_text)
            self.assertIn("RGB 1", csv_text)
            self.assertIn("Front RGBs", csv_text)

            win.engine.show.patch = []
            win.engine.show.fixture_groups = []
            self.assertTrue(li.import_patch_and_groups(json_p))
            self.assertEqual(len(win.engine.show.patch), 3)
            self.assertEqual(len(win.engine.show.fixture_groups), 1)

        # 6. Switching fixtures when NO LightCue is selected loads independent live values (not stuck)
        li.bind_cue(None)
        li.patch_table.selectRow(0)
        li._dimmer_slider.setValue(200)
        li.patch_table.selectRow(2)
        self.assertEqual(li._dimmer_slider.value(), 0)
        self.assertTrue(hasattr(li, "quick_new_grp_btn"))

        # 7. Esc panic -> ` cancel_panic restores active LightCue, dimmer scale, & AudioEngine panic tails
        from core.show_model import AudioCue
        from media.audio_engine import _AudioPipelineHandle

        ac = AudioCue(number="71", name="AudPanic", duration_ms=5000)
        win.engine.show.cues.append(ac)
        win.engine.get_runtime(ac.id).state = CueState.RUNNING
        win.audio._handles[ac.id] = _AudioPipelineHandle(cue=ac, pipeline_str="fakesink", state="PLAYING", current_db=-3.0)
        win.engine.trigger_out_of_band(lc.id)
        self.assertEqual(win.engine.panic(), "fade_out")
        self.assertTrue(win.artnet._panic_active)
        self.assertEqual(len(win.audio._panic_tails), 1)
        win.audio._panic_tails[0].fade_env = 0.15  # simulate mid-panic fade-out
        self.assertTrue(win.engine.cancel_panic())
        self.assertFalse(win.artnet._panic_active)
        self.assertEqual(win.artnet._panic_dimmer_scale, 1.0)
        self.assertEqual(win.engine.get_state(lc.id), CueState.RUNNING)
        self.assertIn(ac.id, win.audio._handles)
        self.assertEqual(win.audio._handles[ac.id].state, "PLAYING")
        self.assertEqual(len(win.audio._panic_tails), 0)
        self.assertAlmostEqual(win.audio._handles[ac.id].current_db, -3.0, delta=0.1)
        self.assertEqual(win.audio._handles[ac.id].fade_env, 1.0)

        # 8. If panic fade has already completed, cancel_panic does nothing and returns False
        win.engine._last_panic_ns = 0
        self.assertEqual(win.engine.panic(), "fade_out")
        win.engine._panic_deadline_ns = win.engine._clock_ns() - 1
        self.assertFalse(win.engine.cancel_panic())
        win.engine.stop_cue(lc.id)
        win.close()


if __name__ == "__main__":
    unittest.main()
