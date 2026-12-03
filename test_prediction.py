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
        g = b.GestureBridge(e.BTN_FORWARD, object(), 1, rate)
        g.set_pointer_context((239.99, False))
        return g


def event(typ, code, value):
    return b.evdev.InputEvent(0, 0, typ, code, value)


class PredictionTests(unittest.TestCase):
    def test_desktop_gate_switches_monitor_and_flushes_on_capture(self):
        g = bridge(240)
        self.assertTrue(g.resampling)
        g.packet([event(e.EV_REL, e.REL_X, 24)], 1)
        self.assertEqual([], g.vmouse.events)
        g.set_pointer_context((120, False))
        self.assertFalse(g.resampling)
        self.assertEqual(g.predictor.actual, g.predictor.emitted)
        g.vmouse.events.clear()
        g.packet([event(e.EV_REL, e.REL_X, 12)], 1.008)
        self.assertIn((e.EV_REL, e.REL_X, 12), g.vmouse.events)
        g.set_pointer_context((239.99, False))
        self.assertTrue(g.resampling)
        g.packet([event(e.EV_REL, e.REL_X, 24)], 1.016)
        g.set_pointer_context((239.99, True))
        self.assertFalse(g.resampling)
        self.assertEqual(g.predictor.actual, g.predictor.emitted)
        g.vmouse.events.clear()
        g.packet([event(e.EV_REL, e.REL_X, 9)], 1.024)
        self.assertIn((e.EV_REL, e.REL_X, 9), g.vmouse.events)
        self.assertEqual(0, g.status()['buffer_ms'])
        g.set_pointer_context((239.99, False))
        self.assertTrue(g.resampling)

    def test_unknown_stale_or_invalid_compositor_state_bypasses(self):
        g = bridge(240)
        for state in [None, (float('nan'), False), (240, 1)]:
            g.set_pointer_context(state)
            self.assertFalse(g.resampling)
            g.packet([event(e.EV_REL, e.REL_X, 7)], 1)
            self.assertEqual(g.predictor.actual, g.predictor.emitted)
        g.set_pointer_context((240, False))
        g.context_seen -= 2
        self.assertFalse(g.resampling)
        g.packet([event(e.EV_REL, e.REL_X, 5)], 1.008)
        self.assertEqual(g.predictor.actual, g.predictor.emitted)

    def test_motion_uses_only_ticks_and_click_flushes_pending_position(self):
        g = bridge(240)
        g.packet([event(e.EV_REL, e.REL_X, 12)], 1)
        self.assertEqual([], g.vmouse.events)
        g._motion(g.predictor.tick(1.008))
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

    def test_constant_speed_interpolates_at_the_display_rate(self):
        for hz in [144, 240, 360]:
            p = b.MotionPredictor()
            previous = sample = 0
            increments = []
            baseline = []
            prior_actual = 0
            for frame in range(hz):
                t = frame / hz
                while sample * .008 <= t:
                    actual = sample * 48
                    p.sample(actual - previous, 0, sample * .008, forward=False)
                    previous = actual
                    sample += 1
                delta = p.tick(t)[0]
                if t > .05:
                    self.assertLessEqual(abs(p.emitted[0] - (t - .008) * 6000), .51)
                    increments.append(delta)
                    baseline.append(previous - prior_actual)
                prior_actual = previous
            mean = sum(increments) / len(increments)
            baseline_mean = sum(baseline) / len(baseline)
            variance = sum((x - mean) ** 2 for x in increments) / len(increments)
            held_variance = sum((x - baseline_mean) ** 2 for x in baseline) / len(baseline)
            self.assertLess(variance, held_variance * .02, (hz, variance, held_variance))

    def test_passthrough_samples_remain_immediate(self):
        p = b.MotionPredictor()
        for i in range(10):
            self.assertEqual((48, 0), p.sample(48, 0, i * .008))
        self.assertEqual((0, 0), p.tick(.076))
        self.assertEqual(480, p.emitted[0])

    def test_stop_never_overshoots_or_corrects_backwards(self):
        p = b.MotionPredictor()
        for i in range(4):
            p.sample(32, 0, i * .008, forward=False)
            self.assertGreaterEqual(p.tick(i * .008 + .004)[0], 0)
        for t in [.029, .031, .033, .04, 5]:
            self.assertGreaterEqual(p.tick(t)[0], 0)
            self.assertLessEqual(p.emitted[0], 128)
        self.assertEqual([128, 0], p.emitted)
        self.assertIsNone(p.last_time)

    def test_deceleration_and_irregular_reports_do_not_generate_reverse_motion(self):
        p = b.MotionPredictor()
        samples = [(i * .008 + (.001 if i % 2 else 0), max(1, 48 - i)) for i in range(45)]
        index = 0
        for frame in range(100):
            t = frame / 240
            while index < len(samples) and samples[index][0] <= t:
                timestamp, count = samples[index]
                p.sample(count, -count, timestamp, forward=False)
                index += 1
            dx, dy = p.tick(t)
            self.assertGreaterEqual(dx, 0)
            self.assertLessEqual(dy, 0)
            self.assertLessEqual(p.emitted[0], p.actual[0])
            self.assertGreaterEqual(p.emitted[1], p.actual[1])
        self.assertEqual(p.actual, p.emitted)

    def test_reversal_stays_within_measured_positions(self):
        p = b.MotionPredictor()
        for i in range(4):
            p.sample(32, 0, i * .008, forward=False)
            p.tick(i * .008 + .004)
        p.sample(-32, 0, .032, forward=False)
        self.assertEqual((16, 0), p.tick(.032))
        self.assertEqual((-16, 0), p.tick(.036))
        self.assertEqual((-16, 0), p.tick(.040))
        self.assertEqual([96, 0], p.emitted)

    def test_flush_cannot_replay_old_motion(self):
        p = b.MotionPredictor()
        for i in range(4):
            p.sample(20, 0, i * .008, forward=False)
            p.tick(i * .008 + .004)
        self.assertEqual((10, 0), p.flush())
        self.assertEqual((0, 0), p.tick(.029))
        self.assertEqual((0, 0), p.tick(.04))
        p.sample(2, 0, 1, forward=False)
        self.assertEqual((1, 0), p.tick(1.004))
        self.assertEqual((1, 0), p.tick(1.009))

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
        self.assertIn((e.EV_REL, e.REL_X, 16), g.vmouse.events)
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
    async def test_context_worker_retries_when_session_bus_starts_later(self):
        g = bridge(240)
        g.set_pointer_context(None)
        def available(deliver, stopped):
            deliver((240, False))
            stopped.wait()
        attempts = 0
        def watch(deliver, stopped):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise OSError("bus not started")
            available(deliver, stopped)
        with patch.object(b, "watch_pointer_context", side_effect=watch) as worker:
            task = asyncio.create_task(g.pointer_context_loop())
            try:
                async with asyncio.timeout(2):
                    while not g.resampling:
                        await asyncio.sleep(.01)
                self.assertEqual(2, worker.call_count)
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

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
