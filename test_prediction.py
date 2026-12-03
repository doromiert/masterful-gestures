import asyncio
import importlib.util
import json
import math
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location("bridge", Path(__file__).with_name("gesture-bridge.py"))
b = importlib.util.module_from_spec(spec)
spec.loader.exec_module(b)
e = b.e


class Sink:
    def __init__(self):
        self.events = []
        self.path = "test"
        self.device = self

    def write(self, typ, code, value):
        self.events.append((typ, code, value))

    def syn(self):
        self.events.append((e.EV_SYN, e.SYN_REPORT, 0))


def bridge(rate="off"):
    with patch.object(b, "make_passthrough", return_value=Sink()), patch.object(b, "make_touchpad", return_value=Sink()):
        return b.GestureBridge(e.BTN_FORWARD, object(), 1, rate)


def event(typ, code, value):
    return b.evdev.InputEvent(0, 0, typ, code, value)


class PredictionTests(unittest.TestCase):
    def test_motion_uses_only_ticks_and_click_flushes_pending_position(self):
        g = bridge(240)
        g.packet([event(e.EV_REL, e.REL_X, 12)], 1)
        self.assertEqual([], g.vmouse.events)
        g._motion(g.predictor.tick(1.004))
        self.assertIn((e.EV_REL, e.REL_X, 12), g.vmouse.events)
        g.vmouse.events.clear()
        g.packet([event(e.EV_REL, e.REL_X, 12)], 1.008)
        self.assertEqual([], g.vmouse.events)
        g.packet([event(e.EV_KEY, e.BTN_LEFT, 1)], 1.009)
        self.assertIn((e.EV_REL, e.REL_X, 12), g.vmouse.events)
        self.assertIn((e.EV_KEY, e.BTN_LEFT, 1), g.vmouse.events)
        self.assertLess(g.vmouse.events.index((e.EV_REL, e.REL_X, 12)),
                        g.vmouse.events.index((e.EV_KEY, e.BTN_LEFT, 1)))
        self.assertEqual((0, 0), g.predictor.tick(1.012))

    def test_faster_source_is_not_downsampled(self):
        g = bridge(60)
        g.packet([event(e.EV_REL, e.REL_X, 12)], 1)
        self.assertFalse(g.resampling)
        self.assertIn((e.EV_REL, e.REL_X, 12), g.vmouse.events)

    def test_constant_speed_reduces_frame_error_across_display_rates(self):
        for hz in [60, 144, 240, 360]:
            p = b.MotionPredictor()
            real = emitted = previous = 0
            sample = 0
            baseline_errors = []
            predicted_errors = []
            for frame in range(hz):
                t = frame / hz
                while sample * .008 <= t:
                    real = round(sample * .008 * 6000)
                    emitted += p.sample(real - previous, 0, sample * .008, forward=False)[0]
                    previous = real
                    sample += 1
                emitted += p.tick(t)[0]
                if t > .05:
                    baseline_errors.append((t * 6000 - real) ** 2)
                    predicted_errors.append((t * 6000 - emitted) ** 2)
            baseline = math.sqrt(sum(baseline_errors) / len(baseline_errors))
            predicted = math.sqrt(sum(predicted_errors) / len(predicted_errors))
            self.assertLess(predicted, baseline * .55, (hz, baseline, predicted))

    def test_samples_are_immediate_and_stopping_settles_without_drift(self):
        p = b.MotionPredictor()
        total = 0
        for i in range(10):
            total += p.sample(48, 0, i * .008)[0]
            self.assertEqual((i + 1) * 48, total)
            total += p.tick(i * .008 + .004)[0]
            self.assertLessEqual(abs(total - (i + 1) * 48), 24)
        total += p.tick(.072 + .011)[0]
        self.assertEqual(480, total)
        self.assertEqual((0, 0), p.tick(5))

    def test_reversal_does_not_extrapolate_old_direction(self):
        p = b.MotionPredictor()
        for i in range(4):
            p.sample(32, 0, i * .008)
        self.assertEqual((16, 0), p.tick(.028))
        self.assertEqual((-48, 0), p.sample(-32, 0, .032))
        self.assertEqual((0, 0), p.tick(.036))

    def test_long_gap_resets_velocity(self):
        p = b.MotionPredictor()
        for i in range(4):
            p.sample(20, 0, i * .008)
        p.sample(2, 0, 1)
        self.assertEqual((0, 0), p.tick(1.004))

    def test_packet_preserves_buttons_wheel_and_one_atomic_sync(self):
        g = bridge()
        g.packet([event(e.EV_REL, e.REL_X, 12), event(e.EV_REL, e.REL_Y, -7),
                  event(e.EV_KEY, e.BTN_LEFT, 1), event(e.EV_REL, e.REL_WHEEL_HI_RES, 120)], 1)
        self.assertIn((e.EV_REL, e.REL_X, 12), g.vmouse.events)
        self.assertIn((e.EV_REL, e.REL_Y, -7), g.vmouse.events)
        self.assertIn((e.EV_KEY, e.BTN_LEFT, 1), g.vmouse.events)
        self.assertIn((e.EV_REL, e.REL_WHEEL_HI_RES, 120), g.vmouse.events)
        self.assertEqual(1, g.vmouse.events.count((e.EV_SYN, e.SYN_REPORT, 0)))

    def test_gesture_trigger_settles_prediction_and_still_moves_touchpad(self):
        g = bridge(240)
        for i in range(4):
            g.packet([event(e.EV_REL, e.REL_X, 32)], i * .008)
        g._motion(g.predictor.tick(.028))
        g.packet([event(e.EV_KEY, e.BTN_FORWARD, 1), event(e.EV_REL, e.REL_X, 20)], .030)
        self.assertTrue(g.holding)
        self.assertIn((e.EV_REL, e.REL_X, -16), g.vmouse.events)
        self.assertIn((e.EV_KEY, e.BTN_TOOL_TRIPLETAP, 1), g.vpad.events)
        self.assertEqual(g.predictor.actual, g.predictor.emitted)

    def test_resync_releases_lost_buttons_and_clears_prediction(self):
        g = bridge(240)
        g.mouse_dev = type("Device", (), {"active_keys": lambda _: []})()
        g.buttons = {e.BTN_LEFT}
        g.resync()
        self.assertIn((e.EV_KEY, e.BTN_LEFT, 0), g.vmouse.events)
        self.assertEqual(set(), g.buttons)

    def test_rate_validation(self):
        for bad in ["nan", "inf", "-1", "0", "3000"]:
            with self.assertRaises(ValueError):
                b.prediction_rate(bad)
        self.assertEqual("auto", b.prediction_rate("auto"))
        self.assertEqual(239.99, b.prediction_rate("239.99"))


class ControlTests(unittest.IsolatedAsyncioTestCase):
    async def test_off_during_refresh_cannot_persist_a_stale_on_request(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, XDG_CONFIG_HOME=td):
            g = bridge()
            waiting = asyncio.Event()
            finish = asyncio.Event()

            async def refresh():
                waiting.set()
                await finish.wait()

            async def request(socket, command, rate):
                reader, writer = await asyncio.open_unix_connection(socket)
                writer.write((json.dumps({"command": command, "rate": rate}) + "\n").encode())
                await writer.drain()
                response = json.loads(await reader.readline())
                writer.close()
                await writer.wait_closed()
                return response

            socket = str(Path(td) / "control.sock")
            with patch.object(g, "update_refresh", side_effect=refresh):
                async with await asyncio.start_unix_server(g.control, path=socket):
                    on = asyncio.create_task(request(socket, "on", "auto"))
                    await waiting.wait()
                    off = await request(socket, "off", "off")
                    self.assertEqual("off", off["mode"])
                    finish.set()
                    await on
            self.assertEqual("off", g.rate)
            self.assertEqual("off", json.loads(b.settings_path().read_text())["rate"])

    async def test_auto_refresh_changes_do_not_block_motion(self):
        g = bridge("auto")
        def delayed_refresh():
            import time
            time.sleep(.025)
            return 239.99
        with patch.object(b, "display_refresh_rate", side_effect=delayed_refresh):
            task = asyncio.create_task(g.update_refresh())
            await asyncio.sleep(.002)
            self.assertFalse(task.done())
            g.packet([event(e.EV_REL, e.REL_X, 12)], 1)
            self.assertIn((e.EV_REL, e.REL_X, 12), g.vmouse.events)
            await task
        self.assertEqual(239.99, g.effective_rate)
        with patch.object(b, "display_refresh_rate", return_value=144):
            await g.update_refresh()
        self.assertEqual(144, g.effective_rate)

    async def test_control_responds_without_blocking_and_persists_privately(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, XDG_CONFIG_HOME=td):
            g = bridge()
            socket = str(Path(td) / "control.sock")
            async with await asyncio.start_unix_server(g.control, path=socket):
                reader, writer = await asyncio.open_unix_connection(socket)
                start = asyncio.get_running_loop().time()
                writer.write(b'{"command":"on","rate":240}\n')
                await writer.drain()
                response = json.loads(await reader.readline())
                self.assertEqual(240, response["effective_hz"])
                self.assertLess(asyncio.get_running_loop().time() - start, .4)
                self.assertEqual(240, json.loads(b.settings_path().read_text())["rate"])
                writer.close()
                await writer.wait_closed()


if __name__ == "__main__":
    unittest.main()
