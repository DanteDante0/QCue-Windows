"""Tests for Followspot Joystick engine, ease-in/out kinematics, Override lock, Hot Strobe, and Web Remote."""

import json
import os
import tempfile
import unittest
from pathlib import Path

from core.artnet import ArtNetEngine, split_16bit
from core.engine import CueEngine
from core.joystick_engine import JoystickEngine
from core.joystick_profiles import default_joystick_slot, load_joystick_profiles
from core.show_model import LightCue, MemoCue, PatchedFixture, Show, load_show, save_show
from core.web_remote import WebRemoteServer


class JoystickFollowspotTests(unittest.TestCase):
    def _build_show_and_engines(self):
        show = Show(show_name="JoyTest")
        show.patch = [
            PatchedFixture(
                channel_num=1,
                label="Moving Spot 1",
                profile_id="generic_moving_spot_16bit",
                universe=0,
                dmx_address=1,
            )
        ]
        # Ensure custom minimal moving-head profile is registered in ArtNet
        mover_prof = {
            "id": "generic_moving_spot_16bit",
            "name": "Mover 16bit Test",
            "footprint": 9,
            "virtual_dimmer": False,
            "channels": [
                {"offset": 0, "role": "pan_coarse", "label": "Pan", "default": 128},
                {"offset": 1, "role": "pan_fine", "label": "Pan Fine", "default": 0},
                {"offset": 2, "role": "tilt_coarse", "label": "Tilt", "default": 64},
                {"offset": 3, "role": "tilt_fine", "label": "Tilt Fine", "default": 0},
                {"offset": 4, "role": "dimmer", "label": "Dimmer", "default": 0},
                {"offset": 5, "role": "strobe", "label": "Strobe", "default": 0},
                {"offset": 6, "role": "gobo", "label": "Gobo", "default": 0},
                {"offset": 7, "role": "color_macro", "label": "Color Wheel", "default": 0},
                {"offset": 8, "role": "red", "label": "Red", "default": 0},
            ],
        }
        show.custom_profiles = [mover_prof]
        slot = default_joystick_slot(1)
        slot["target_channel_num"] = 1
        slot["smoothness"] = 0.65
        slot["travel_speed_pct"] = 40.0
        slot["device_id"] = "web_remote"
        show.joystick_slots = [slot]

        artnet = ArtNetEngine(enable_socket=False)
        artnet.configure_from_show(show)
        joy = JoystickEngine(artnet=artnet)
        joy.configure_from_show(show)
        eng = CueEngine(show=show, artnet=artnet)
        eng.set_joystick_engine(joy)
        return show, artnet, joy, eng, slot

    def test_cue_arming_vs_manual_override_lock(self) -> None:
        clock = [1_000_000_000]
        show = Show(show_name="JoyClock")
        show.patch = [
            PatchedFixture(channel_num=1, label="Spot 1", profile_id="generic_moving_spot_16bit", universe=0, dmx_address=1)
        ]
        show.custom_profiles = [self._build_show_and_engines()[0].custom_profiles[0]]
        slot = default_joystick_slot(1)
        slot["target_channel_num"] = 1
        slot["device_id"] = "web_remote"
        show.joystick_slots = [slot]
        show.settings.go_debounce_ms = 0
        artnet = ArtNetEngine(enable_socket=False)
        artnet.configure_from_show(show)
        joy = JoystickEngine(artnet=artnet)
        joy.configure_from_show(show)
        eng = CueEngine(show=show, artnet=artnet, clock_ns=lambda: clock[0])
        eng.set_joystick_engine(joy)

        q_arm = LightCue(number="1", name="Arm Spot", joystick_armed=True, duration_ms=0, fade_time_ms=0)
        q_off_timed = LightCue(number="2", name="Fade Off Spot", joystick_armed=False, duration_ms=2000, fade_time_ms=2000)
        q_disarm_now = LightCue(number="3", name="Snap Off Spot", joystick_armed=False, duration_ms=0, fade_time_ms=0)
        show.cues = [q_arm, q_off_timed, q_disarm_now]
        eng.set_standby(q_arm.id)

        # Initially disarmed: stick input ignored
        joy.ingest_web_input(slot["id"], touch_xy=(1.0, 0.0))
        joy.step(0.025)
        self.assertFalse(joy.any_active)
        self.assertEqual(artnet.get_followspot_override(1), {})

        # Trigger cue with joystick_armed=True -> slot becomes active immediately
        eng.go()
        self.assertTrue(joy.cue_armed)
        joy.step(0.025)
        self.assertTrue(joy.any_active)
        pan_before = joy.runtime_for(slot["id"]).pan_f
        joy.ingest_web_input(slot["id"], touch_xy=(1.0, 0.0))
        joy.step(0.05)
        self.assertGreater(joy.runtime_for(slot["id"]).pan_f, pan_before)

        # Trigger cue with joystick_armed=False and duration=2000ms -> stays armed DURING the 2000ms fade!
        eng.go()
        self.assertTrue(joy.cue_armed)
        joy.step(0.025)
        self.assertTrue(joy.any_active)
        clock[0] += 1_500_000_000  # 1.5s < 2.0s
        eng.tick()
        self.assertTrue(joy.cue_armed)

        # Once the 2000ms duration finishes -> disarms cleanly!
        clock[0] += 600_000_000  # 2.1s >= 2.0s
        eng.tick()
        self.assertFalse(joy.cue_armed)
        joy.step(0.025)
        self.assertFalse(joy.any_active)
        self.assertEqual(artnet.get_followspot_override(1), {})

        # If another timed off-cue starts then is interrupted by an arm-cue, stale off-cue must not disarm it
        eng.set_standby(q_arm.id)
        eng.go()
        self.assertTrue(joy.cue_armed)
        eng.set_standby(q_off_timed.id)
        eng.go()
        clock[0] += 500_000_000
        eng.tick()
        eng.set_standby(q_arm.id)
        eng.go()
        clock[0] += 2_000_000_000
        eng.tick()
        self.assertTrue(joy.cue_armed)

        # Trigger 0ms off-cue -> disarms immediately
        eng.set_standby(q_disarm_now.id)
        eng.go()
        self.assertFalse(joy.cue_armed)
        joy.step(0.025)
        self.assertFalse(joy.any_active)

        # Press Joystick Override button (btn:6 in default Xbox profile) -> unlocks even while cue-disarmed
        joy.ingest_web_input(slot["id"], pressed=["btn:6"])
        joy.step(0.025)
        self.assertTrue(joy.has_manual_override)
        self.assertTrue(joy.runtime_for(slot["id"]).active_control)

        # Firing another disarm cue MUST NOT strip manual override
        eng.set_standby(q_disarm_now.id)
        eng.go()
        self.assertTrue(joy.has_manual_override)
        self.assertTrue(joy.runtime_for(slot["id"]).active_control)

        # Pressing Override again releases control when cue is disarmed
        joy.ingest_web_input(slot["id"], pressed=[])
        joy.step(0.025)
        joy.ingest_web_input(slot["id"], pressed=["btn:6"])
        joy.step(0.025)
        self.assertFalse(joy.has_manual_override)
        self.assertFalse(joy.runtime_for(slot["id"]).active_control)

    def test_ease_in_ease_out_kinematics_and_hot_strobe_restore(self) -> None:
        show, artnet, joy, eng, slot = self._build_show_and_engines()
        joy.set_manual_override(slot["id"], True)

        # Ease-in: first step accelerates smoothly from 0, doesn't teleport at max velocity immediately
        joy.ingest_web_input(slot["id"], touch_xy=(1.0, 0.0))
        joy.step(0.025)
        v1 = joy.runtime_for(slot["id"]).vel_pan
        joy.step(0.025)
        v2 = joy.runtime_for(slot["id"]).vel_pan
        max_vel = (slot["travel_speed_pct"] / 100.0) * 65535.0
        self.assertGreater(v1, 0.0)
        self.assertLess(v1, max_vel * 0.5)
        self.assertGreater(v2, v1)

        # Ease-out: releasing stick glides velocity down instead of snapping to 0 in one frame
        joy.ingest_web_input(slot["id"], touch_xy=(0.0, 0.0))
        joy.step(0.025)
        v_rel = joy.runtime_for(slot["id"]).vel_pan
        self.assertGreater(v_rel, 0.0)
        self.assertLess(v_rel, v2)

        # Hot strobe hold flash + restore
        joy.trigger_slot_action(slot["id"], "dimmer_set", 120)
        joy.trigger_slot_action(slot["id"], "gobo_next")  # moves to Gobo 1 (val 32)
        joy.ingest_web_input(slot["id"], hold_strobe=True)
        joy.step(0.025)
        frames = artnet.evaluate_frame()
        # offset 4 dimmer=255, offset 5 strobe=210, offset 6 gobo=32
        self.assertEqual(frames[0][4], 255)
        self.assertEqual(frames[0][5], 210)
        self.assertEqual(frames[0][6], 32)

        # Release hot strobe -> dimmer restores to 120 and strobe returns to 0
        joy.ingest_web_input(slot["id"], hold_strobe=False)
        joy.step(0.025)
        frames2 = artnet.evaluate_frame()
        self.assertEqual(frames2[0][4], 120)
        self.assertEqual(frames2[0][5], 0)
        self.assertEqual(frames2[0][6], 32)

        # LightCue underneath updates red channel WITHOUT wiping Joystick Pan/Tilt or Gobo
        lc = LightCue(
            number="10",
            name="Cue Color",
            fade_time_ms=0,
            duration_ms=0,
            fixture_states={"1": {"dimmer": 200, "rgbwauv": [180, 0, 0, 0, 0, 0]}},
        )
        show.cues.append(lc)
        eng.trigger_out_of_band(lc.id)
        frames3 = artnet.evaluate_frame()
        self.assertEqual(frames3[0][8], 180)
        exp_pc, exp_pf = split_16bit(int(round(joy.runtime_for(slot["id"]).pan_f)))
        self.assertEqual((frames3[0][0], frames3[0][1]), (exp_pc, exp_pf))

    def test_persistence_profiles_ui_and_web_remote(self) -> None:
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication
        from ui.main_window import ShowCueMainWindow

        profs = load_joystick_profiles()
        self.assertGreaterEqual(len(profs), 3)

        app = QApplication.instance() or QApplication([])
        win = ShowCueMainWindow(safe_mode=True, start_artnet=False)
        self.assertIsNotNone(win.light_inspector.joystick_panel)

        # Add a slot via UI and verify persistence in .cueshow + Web Remote payload
        win.light_inspector.joystick_panel._add_slot()
        self.assertEqual(len(win.engine.show.joystick_slots), 1)
        sid = win.engine.show.joystick_slots[0]["id"]

        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "joy.cueshow"
            save_show(win.engine.show, p)
            loaded = load_show(p)
            self.assertEqual(len(loaded.joystick_slots), 1)
            self.assertEqual(loaded.joystick_slots[0]["id"], sid)

        st = win.web_remote._build_state()
        self.assertIn("joystick", st)
        self.assertEqual(len(st["joystick"]["slots"]), 1)

        # Verify Override button updates MainWindow status badge next to Systems OK
        win.joystick.set_manual_override(sid, True)
        app.processEvents()
        self.assertIn("OVERRIDE", win.joystick_status_btn.text())

        # Verify 2D Stage Pad & spinboxes update live from Joystick followspot movement
        win.engine.show.custom_profiles = [
            {
                "id": "spot_16bit_ui_test",
                "name": "Spot 16bit",
                "footprint": 5,
                "virtual_dimmer": False,
                "channels": [
                    {"offset": 0, "role": "pan_coarse", "label": "Pan", "default": 128},
                    {"offset": 1, "role": "pan_fine", "label": "Pan Fine", "default": 0},
                    {"offset": 2, "role": "tilt_coarse", "label": "Tilt", "default": 64},
                    {"offset": 3, "role": "tilt_fine", "label": "Tilt Fine", "default": 0},
                    {"offset": 4, "role": "dimmer", "label": "Dimmer", "default": 0},
                ],
            }
        ]
        win.engine.show.patch = [
            PatchedFixture(channel_num=1, label="Spot 1", profile_id="spot_16bit_ui_test", universe=0, dmx_address=1)
        ]
        win.artnet.configure_from_show(win.engine.show)
        win.light_inspector.bind_show(win.engine.show)
        win.engine.show.joystick_slots[0]["target_channel_num"] = 1
        win.engine.show.joystick_slots[0]["device_id"] = "web_remote"
        win.joystick.configure_from_show(win.engine.show)
        win.joystick.set_manual_override(sid, True)
        win.show()
        win.inspector_tabs.setCurrentWidget(win.light_inspector)
        win.joystick.ingest_web_input(sid, touch_xy=(1.0, -0.5))
        win.joystick.step(0.05)
        win.light_inspector._poll_chase_slider_feedback()
        rt = win.joystick.runtime_for(sid)
        self.assertEqual(win.light_inspector.stage_pad.pan_16bit, int(round(rt.pan_f)))
        self.assertEqual(win.light_inspector.pan_spin.value(), int(round(rt.pan_f)))
        snap = win.light_inspector._snapshot_active_fixture_states()
        self.assertEqual(snap["1"]["pan_16bit"], int(round(rt.pan_f)))

        # Verify live Web Remote HTTP endpoints on an ephemeral port (never collides with live app on 7774)
        import urllib.request

        win._restart_web_remote(0)
        self.assertTrue(win.web_remote.is_running)
        self.addCleanup(win.web_remote.stop)
        url = win.web_remote.url
        req_html = urllib.request.urlopen(url, timeout=2.0).read().decode("utf-8")
        self.assertIn('data-panel="transport"', req_html)
        self.assertIn('data-panel="joystick"', req_html)
        self.assertIn("HOLD STROBE", req_html)

        req_joy = urllib.request.Request(
            f"{url}/api/joystick",
            data=json.dumps({"slot_id": sid, "touch_xy": [0.8, -0.4], "hold_strobe": False}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        res_joy = json.loads(urllib.request.urlopen(req_joy, timeout=2.0).read().decode("utf-8"))
        self.assertTrue(res_joy["ok"])

        req_act = urllib.request.Request(
            f"{url}/api/joystick_action",
            data=json.dumps({"slot_id": sid, "action": "joystick_override"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        res_act = json.loads(urllib.request.urlopen(req_act, timeout=2.0).read().decode("utf-8"))
        self.assertTrue(res_act["ok"])
        self.assertFalse(res_act["joystick"]["manual_override"])

        # Verify Stage Pad toggle buttons (Invert H, Invert V, Joystick arm) & Record Cue persistence
        self.assertTrue(win.light_inspector.invert_h_chk.isCheckable())
        self.assertTrue(win.light_inspector.invert_v_chk.isCheckable())
        self.assertTrue(win.light_inspector.joy_arm_btn.isCheckable())
        self.assertFalse(hasattr(win, "b_joystick"))
        win.light_inspector.joy_arm_btn.setChecked(True)
        win.light_inspector._on_record_cue_clicked()
        rec = win._selected_cue()
        self.assertIsInstance(rec, LightCue)
        self.assertTrue(rec.joystick_armed)

        # Verify triggering GO to a next cue with different saved/home pan/tilt NEVER flickers stage_pad
        q_joy = LightCue(number="20", name="Spot Fade", joystick_armed=True, duration_ms=2000, fade_time_ms=2000)
        q_next = LightCue(
            number="21",
            name="Next Preset",
            joystick_armed=False,
            duration_ms=2000,
            fade_time_ms=2000,
            fixture_states={"1": {"dimmer": 255, "pan_16bit": 5000, "tilt_16bit": 5000}},
        )
        win.engine.show.cues.extend([q_joy, q_next])
        win.engine.show.settings.go_debounce_ms = 0
        win.cue_model.refresh_all()
        row_j = win.cue_model.row_for_cue(q_joy.id)
        win.cue_table.selectRow(row_j)
        win.engine.set_standby(q_joy.id)
        win._trigger_go()
        win.joystick.ingest_web_input(sid, touch_xy=(1.0, 0.0))
        win.joystick.step(0.1)
        expected_pan = int(round(win.joystick.runtime_for(sid).pan_f))
        win.light_inspector._poll_chase_slider_feedback()
        self.assertEqual(win.light_inspector.stage_pad.pan_16bit, expected_pan)

        # Advance table row to q_next (simulating standby advance while Joystick is active): zero flicker!
        win.cue_table.selectRow(win.cue_model.row_for_cue(q_next.id))
        self.assertEqual(win.light_inspector.stage_pad.pan_16bit, expected_pan)

        # Immediate toggle on joy_arm_btn updates cue directly
        win.light_inspector.joy_arm_btn.setChecked(True)
        self.assertTrue(q_next.joystick_armed)

        # Verify Profile Apply button is disabled until profile selection actually changes
        jp = win.light_inspector.joystick_panel
        self.assertFalse(jp.apply_prof_btn.isEnabled())
        alt_idx = 1 if jp.profile_combo.count() > 1 else 0
        if jp.profile_combo.count() > 1:
            jp.profile_combo.setCurrentIndex(alt_idx)
            self.assertTrue(jp.apply_prof_btn.isEnabled())
            jp.apply_prof_btn.click()
            self.assertFalse(jp.apply_prof_btn.isEnabled())

        # Verify clickable parameter extraction + Value vs Slider toggle mode
        win.light_inspector._left_tabs.setCurrentWidget(jp)
        jp.sub_tabs.setCurrentIndex(1)
        win.light_inspector._dimmer_slider.setValue(177)
        dim_lbl_widget = win.light_inspector._core_slider_rows["dimmer"][0]
        from PySide6.QtCore import QPointF, Qt
        from PySide6.QtGui import QMouseEvent

        click_ev = QMouseEvent(
            QMouseEvent.MouseButtonPress,
            QPointF(5, 5),
            Qt.LeftButton,
            Qt.LeftButton,
            Qt.NoModifier,
        )
        jp.map_table.clearSelection()
        prev_rows = jp.map_table.rowCount()
        dim_lbl_widget.mousePressEvent(click_ev)
        self.assertEqual(jp.map_table.rowCount(), prev_rows + 1)
        last_r = jp.map_table.rowCount() - 1
        self.assertEqual(win.engine.show.joystick_slots[0]["mappings"][last_r]["param_key"], "dimmer")
        self.assertEqual(win.engine.show.joystick_slots[0]["mappings"][last_r]["value"], 177)
        self.assertEqual(win.engine.show.joystick_slots[0]["mappings"][last_r]["mode"], "value")

        # Value mode triggers fixed saved 177
        win.joystick.set_manual_override(sid, True)
        win.light_inspector._dimmer_slider.setValue(40)
        win.joystick.ingest_web_input(sid, pressed=["btn:0"])
        win.joystick.step(0.025)
        self.assertEqual(win.artnet.get_followspot_override(1).get("dimmer"), 177)

        # Toggle row to Slider mode -> button latches & rides the live Dimmer slider!
        mode_btn = jp.map_table.cellWidget(last_r, 2)
        mode_btn.click()
        self.assertEqual(win.engine.show.joystick_slots[0]["mappings"][last_r]["mode"], "slider")
        win.joystick.ingest_web_input(sid, pressed=[])
        win.joystick.step(0.025)
        win.joystick.ingest_web_input(sid, pressed=["btn:0"])
        win.joystick.step(0.025)
        self.assertEqual(win.artnet.get_followspot_override(1).get("dimmer"), 40)
        win.light_inspector._dimmer_slider.setValue(225)
        win.joystick.ingest_web_input(sid, pressed=[])
        win.joystick.step(0.025)
        self.assertEqual(win.artnet.get_followspot_override(1).get("dimmer"), 225)

        # Verify favorite color preset maps as RGB value & triggers full RGBW/RGB output
        jp.map_table.clearSelection()
        jp.map_table.setCurrentCell(-1, -1)
        prev_rows2 = jp.map_table.rowCount()
        jp.capture_color_preset(12, 200, 150)
        self.assertEqual(jp.map_table.rowCount(), prev_rows2 + 1)
        cr = jp.map_table.rowCount() - 1
        self.assertEqual(win.engine.show.joystick_slots[0]["mappings"][cr]["param_key"], "color:rgb:12,200,150")
        win.joystick.ingest_web_input(sid, pressed=[])
        win.joystick.step(0.025)
        win.joystick.ingest_web_input(sid, pressed=["btn:0"])
        win.joystick.step(0.025)
        self.assertEqual(win.artnet.get_followspot_override(1).get("rgbwauv"), [12, 200, 150, 0, 0, 0])

        # Verify analog trigger dimmer auto-detects both [0, 1] and [-1, 1] drivers and fast-release snaps cleanly to 0
        win.engine.show.joystick_slots[0]["trigger_dimmer_axis"] = 5
        win.engine.show.joystick_slots[0]["trigger_dimmer_invert"] = False
        rt_trig = win.joystick.runtime_for(sid)
        # Case A: [0.0 .. 1.0] driver (0.0 at rest must NOT jump to 128!)
        rt_trig.axis_seen_min.clear()
        rt_trig.dimmer_override = None
        rt_trig.trigger_dimmer_active = False
        win.joystick.ingest_web_input(sid, axes={5: 0.0}, pressed=[])
        win.joystick.step(0.025)
        self.assertIsNone(rt_trig.dimmer_override)
        win.joystick.ingest_web_input(sid, axes={5: 1.0}, pressed=[])
        win.joystick.step(0.025)
        self.assertEqual(rt_trig.dimmer_override, 255)
        win.joystick.ingest_web_input(sid, axes={5: 0.0}, pressed=[])
        win.joystick.step(0.025)
        self.assertEqual(rt_trig.dimmer_override, 0)
        # Case B: [-1.0 .. 1.0] SDL2 driver (linear with no jump at 0.0, fast-release to -1.0 hits 0)
        win.joystick.ingest_web_input(sid, axes={5: -1.0}, pressed=[])
        win.joystick.step(0.025)
        self.assertEqual(rt_trig.dimmer_override, 0)
        win.joystick.ingest_web_input(sid, axes={5: 1.0}, pressed=[])
        win.joystick.step(0.025)
        self.assertEqual(rt_trig.dimmer_override, 255)
        win.joystick.ingest_web_input(sid, axes={5: 0.0}, pressed=[])
        win.joystick.step(0.025)
        self.assertEqual(rt_trig.dimmer_override, 128)
        win.joystick.ingest_web_input(sid, axes={5: -1.0}, pressed=[])
        win.joystick.step(0.025)
        self.assertEqual(rt_trig.dimmer_override, 0)
        win.joystick.step(0.025)
        self.assertEqual(rt_trig.dimmer_override, 0)

        # Verify new Press (Trigger vs Hold) and Time (fade_ms) columns on Button Mappings
        self.assertEqual(jp.map_table.columnCount(), 6)
        self.assertEqual(jp.map_table.horizontalHeaderItem(4).text(), "Press")
        self.assertEqual(jp.map_table.horizontalHeaderItem(5).text(), "Time")

        # 1) Hold + 0.00s: dimmer snaps to 200 while held and reverts cleanly on release
        slot_cfg = win.engine.show.joystick_slots[0]
        slot_cfg["trigger_dimmer_axis"] = -1
        slot_cfg["mappings"] = [
            {
                "input_type": "button",
                "input_code": "btn:2",
                "input_label": "Btn 2",
                "action": "param",
                "param_key": "dimmer",
                "param_label": "Dimmer",
                "mode": "value",
                "value": 200,
                "press_mode": "hold",
                "fade_ms": 0,
            },
            {
                "input_type": "button",
                "input_code": "btn:3",
                "input_label": "Btn 3",
                "action": "param",
                "param_key": "color:rgb:255,0,0",
                "param_label": "Color #ff0000",
                "mode": "value",
                "value": 0,
                "press_mode": "trigger",
                "fade_ms": 1000,
            },
        ]
        jp._syncing = True
        jp._rebuild_mappings_table(slot_cfg)
        jp._syncing = False
        self.assertTrue(jp.map_table.cellWidget(0, 4).isChecked())
        self.assertEqual(jp.map_table.cellWidget(0, 4).text(), "Hold")
        self.assertFalse(jp.map_table.cellWidget(1, 4).isChecked())
        self.assertEqual(jp.map_table.cellWidget(1, 4).text(), "Trigger")
        self.assertAlmostEqual(jp.map_table.cellWidget(1, 5).value(), 1.0, places=2)

        rt_trig.dimmer_override = 50
        win.joystick.ingest_web_input(sid, pressed=[])
        win.joystick.step(0.025)
        win.joystick.ingest_web_input(sid, pressed=["btn:2"])
        win.joystick.step(0.025)
        self.assertEqual(rt_trig.dimmer_override, 200)
        win.joystick.ingest_web_input(sid, pressed=[])
        win.joystick.step(0.025)
        self.assertEqual(rt_trig.dimmer_override, 50)

        # 2) Trigger + 1.00s fade: color smoothly fades halfway at 0.5s and completes at 1.0s
        rt_trig.color_active_override = {"rgbwauv": [0, 0, 200, 0, 0, 0]}
        win.joystick.ingest_web_input(sid, pressed=["btn:3"])
        win.joystick.step(0.5)
        mid_rgb = rt_trig.color_active_override["rgbwauv"]
        self.assertTrue(100 <= mid_rgb[0] <= 155, f"Expected mid fade red ~128, got {mid_rgb}")
        self.assertTrue(80 <= mid_rgb[2] <= 120, f"Expected mid fade blue ~100, got {mid_rgb}")
        win.joystick.ingest_web_input(sid, pressed=[])
        win.joystick.step(0.5)
        self.assertEqual(rt_trig.color_active_override["rgbwauv"], [255, 0, 0, 0, 0, 0])

        # 3) Hold + 1.00s fade: fades in while held, fades back to previous on release
        slot_cfg["mappings"][0]["fade_ms"] = 1000
        rt_trig.dimmer_override = 0
        win.joystick.ingest_web_input(sid, pressed=["btn:2"])
        win.joystick.step(0.5)
        self.assertTrue(85 <= rt_trig.dimmer_override <= 115, f"Expected mid fade dimmer ~100, got {rt_trig.dimmer_override}")
        win.joystick.ingest_web_input(sid, pressed=[])
        win.joystick.step(0.5)
        self.assertTrue(40 <= rt_trig.dimmer_override <= 60, f"Expected mid fade-out dimmer ~50, got {rt_trig.dimmer_override}")
        win.joystick.step(0.5)
        self.assertEqual(rt_trig.dimmer_override, 0)

        # 3b) Rapid repeated Hold + Time taps must NOT ratchet the resting baseline upward!
        slot_cfg["mappings"][0]["fade_ms"] = 1000
        rt_trig.dimmer_override = 0
        for _ in range(5):
            win.joystick.ingest_web_input(sid, pressed=["btn:2"])
            win.joystick.step(0.2)
            win.joystick.ingest_web_input(sid, pressed=[])
            win.joystick.step(0.1)
        # Wait out the final fade-out -> must return ALL the way back to original 0!
        win.joystick.step(1.1)
        self.assertEqual(rt_trig.dimmer_override, 0)

        # 1b) Hold when NO prior override exists -> UI slider must restore back to underlying Art-Net value on release
        slot_cfg["mappings"][0]["fade_ms"] = 0
        rt_trig.dimmer_override = None
        win.joystick.ingest_web_input(sid, pressed=[])
        win.joystick.step(0.025)
        win.artnet.evaluate_frame()
        win.light_inspector._poll_chase_slider_feedback()
        base_ui_dim = win.light_inspector._dimmer_slider.value()
        win.joystick.ingest_web_input(sid, pressed=["btn:2"])
        win.joystick.step(0.025)
        win.artnet.evaluate_frame()
        win.light_inspector._poll_chase_slider_feedback()
        self.assertEqual(win.light_inspector._dimmer_slider.value(), 200)
        win.joystick.ingest_web_input(sid, pressed=[])
        win.joystick.step(0.025)
        win.artnet.evaluate_frame()
        win.light_inspector._poll_chase_slider_feedback()
        self.assertIsNone(rt_trig.dimmer_override)
        self.assertEqual(win.light_inspector._dimmer_slider.value(), base_ui_dim)

        # Verify explicit input source separation: Unassigned (""), Web Remote Only ("web_remote"), or Local Controller
        from core.joystick_engine import DetectedController, WEB_REMOTE_DEVICE_ID

        win.joystick.set_manual_override(sid, True)
        app.processEvents()
        self.assertIn("OVERRIDE: Followspot 1", win.joystick_status_btn.text())
        win.joystick.set_manual_override(sid, False)

        slot_unassigned = {"id": "auto-a", "name": "Spot A", "enabled": True, "device_id": ""}
        slot_web = {"id": "auto-w", "name": "Spot W", "enabled": True, "device_id": WEB_REMOTE_DEVICE_ID}
        slot_local = {"id": "auto-l", "name": "Spot L", "enabled": True, "device_id": "Xbox Pad#g1"}
        win.engine.show.joystick_slots = [slot_unassigned, slot_web, slot_local]
        win.joystick._devices = [DetectedController(index=0, name="Xbox Pad", guid="g1", device_id="Xbox Pad#g1", num_axes=6, num_buttons=11, num_hats=1)]
        self.assertIsNone(win.joystick._match_device_index(slot_unassigned))
        self.assertIsNone(win.joystick._match_device_index(slot_web))
        self.assertEqual(win.joystick._match_device_index(slot_local), 0)
        ws = win.joystick.build_web_state()["slots"]
        ws_by_id = {s["id"]: s for s in ws}
        self.assertFalse(ws_by_id["auto-a"]["is_web_remote"])
        self.assertTrue(ws_by_id["auto-w"]["is_web_remote"])
        self.assertFalse(ws_by_id["auto-l"]["is_web_remote"])

        win.close()
