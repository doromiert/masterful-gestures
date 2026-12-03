#!/usr/bin/env python3
"""
gesture-bridge: hold a mouse button + move → 3-finger touchpad swipe.
"""

import argparse
import asyncio
import contextlib
from collections import deque
import fcntl
import json
import logging
import math
import os
import signal
import struct
import sys
import tempfile
import threading
import time
from pathlib import Path

import evdev
from evdev import InputDevice, UInput, ecodes as e

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
log = logging.getLogger("gesture-bridge")

LOCK_THRESHOLD = 8
CONTROL_SOCKET = "/run/masterful-gestures/control.sock"


def prediction_rate(value):
    if value in ("auto", "off"):
        return value
    number = float(value)
    if not math.isfinite(number) or not 24 <= number <= 2000:
        raise ValueError("rate must be auto, off, or 24–2000 Hz")
    return number


class MotionPredictor:
    """Interpolate measured positions one source interval behind, never ahead."""

    def __init__(self):
        self.actual = [0, 0]
        self.emitted = [0, 0]
        self.last_time = None
        self.period = 0.008
        self.samples = deque(maxlen=128)
        self.playhead = float("-inf")

    def _emit(self, target):
        rounded = [round(x) for x in target]
        delta = tuple(rounded[i] - self.emitted[i] for i in range(2))
        self.emitted = rounded
        return delta

    def sample(self, dx, dy, timestamp, forward=True):
        previous = self.actual.copy()
        self.actual[0] += dx
        self.actual[1] += dy
        dt = timestamp - self.last_time if self.last_time is not None else 0
        if 0.0005 <= dt <= 0.030:
            self.period = 0.8 * self.period + 0.2 * dt
        if not self.samples:
            self.samples.append((timestamp - self.period, previous))
        self.samples.append((timestamp, self.actual.copy()))
        self.last_time = timestamp
        return self.flush() if forward else (0, 0)

    def tick(self, timestamp):
        if self.last_time is None:
            return (0, 0)
        # A changing source-rate estimate must not move playback backwards.
        self.playhead = max(self.playhead, timestamp - self.period)
        if self.playhead >= self.last_time:
            return self.settle()
        while len(self.samples) > 1 and self.samples[1][0] <= self.playhead:
            self.samples.popleft()
        if len(self.samples) < 2:
            return (0, 0)
        (start, left), (end, right) = self.samples[0], self.samples[1]
        fraction = max(0.0, min(1.0, (self.playhead - start) / (end - start))) if end > start else 1.0
        return self._emit([left[i] + (right[i] - left[i]) * fraction for i in range(2)])

    def flush(self):
        self.samples.clear()
        self.playhead = float("-inf")
        return self._emit(self.actual)

    def settle(self):
        delta = self.flush()
        self.last_time = None
        return delta


def display_refresh_rate():
    # Display metadata only; never run D-Bus I/O in the input event loop.
    from gi.repository import Gio
    connection = Gio.DBusConnection.new_for_address_sync(
        f"unix:path=/run/user/{os.getuid()}/bus",
        Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT | Gio.DBusConnectionFlags.MESSAGE_BUS_CONNECTION,
        None, None,
    )
    try:
        state = connection.call_sync(
            "org.gnome.Mutter.DisplayConfig", "/org/gnome/Mutter/DisplayConfig",
            "org.gnome.Mutter.DisplayConfig", "GetCurrentState", None, None,
            Gio.DBusCallFlags.NONE, 500, None,
        ).unpack()
        rates = [mode[3] for monitor in state[1] for mode in monitor[1] if mode[6].get("is-current", False)]
        return max(rates, default=0.0)
    finally:
        connection.close_sync(None)


def watch_pointer_context(deliver, stopped, address=None):
    """Keep compositor I/O and its GLib dispatch outside the input loop."""
    from gi.repository import Gio, GLib
    context = GLib.MainContext.new()
    context.push_thread_default()
    connection = None
    try:
        connection = Gio.DBusConnection.new_for_address_sync(
            address or f"unix:path=/run/user/{os.getuid()}/bus",
            Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT | Gio.DBusConnectionFlags.MESSAGE_BUS_CONNECTION,
            None, None,
        )
        def changed(_connection, _sender, _path, _interface, _signal, parameters):
            deliver(parameters.unpack())
        subscription = connection.signal_subscribe(
            "org.gnome.Mutter.DisplayConfig", "org.gnome.Mutter.DisplayConfig", "PointerContextChanged",
            "/org/gnome/Mutter/DisplayConfig", None, Gio.DBusSignalFlags.NONE, changed,
        )
        main_loop = GLib.MainLoop.new(context, False)
        def poll(_data=None):
            if stopped.is_set():
                main_loop.quit()
                return GLib.SOURCE_REMOVE
            if connection.is_closed():
                deliver(None)
                main_loop.quit()
                return GLib.SOURCE_REMOVE
            try:
                result = connection.call_sync(
                    "org.gnome.Mutter.DisplayConfig", "/org/gnome/Mutter/DisplayConfig",
                    "org.gnome.Mutter.DisplayConfig", "GetPointerContext", None,
                    GLib.VariantType.new("(db)"), Gio.DBusCallFlags.NONE, 150, None,
                )
                deliver(result.unpack())
            except GLib.Error:
                deliver(None)
            return GLib.SOURCE_CONTINUE
        timer = GLib.timeout_source_new(250)
        timer.set_callback(poll)
        timer.attach(context)
        try:
            poll()
            main_loop.run()
        finally:
            timer.destroy()
        connection.signal_unsubscribe(subscription)
    finally:
        if connection is not None:
            connection.close_sync(None)
        context.pop_thread_default()


def settings_path():
    return Path(os.environ.get("XDG_CONFIG_HOME", str(Path.home() / ".private/Config"))) / "masterful-gestures/prediction.json"


def save_rate(rate):
    path = settings_path()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, temporary = tempfile.mkstemp(prefix=".prediction-", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as stream:
            json.dump({"rate": rate}, stream)
            stream.write("\n")
        os.replace(temporary, path)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(temporary)


async def input_events(device):
    # python-evdev 1.9.3's async iterator leaves a future behind on cancellation.
    loop = asyncio.get_running_loop()
    while True:
        ready = loop.create_future()

        def readable():
            if not ready.done():
                ready.set_result(None)

        loop.add_reader(device.fd, readable)
        try:
            await ready
        finally:
            loop.remove_reader(device.fd)
        try:
            for event in device.read():
                yield event
        except BlockingIOError:
            continue

TOUCH_SLOTS = [
    (2048 - 80, 1536),
    (2048,      1536),
    (2048 + 80, 1536),
]
BASE_TRACKING_IDS = [100, 101, 102]

TOUCHPAD_CAPS = {
    e.EV_KEY: [
        e.BTN_TOUCH,
        e.BTN_TOOL_FINGER,
        e.BTN_TOOL_DOUBLETAP,
        e.BTN_TOOL_TRIPLETAP,
    ],
    e.EV_ABS: [
        (e.ABS_X,              evdev.AbsInfo(value=0, min=0, max=4096,    fuzz=0, flat=0, resolution=32)),
        (e.ABS_Y,              evdev.AbsInfo(value=0, min=0, max=3072,    fuzz=0, flat=0, resolution=32)),
        (e.ABS_MT_SLOT,        evdev.AbsInfo(value=0, min=0, max=4,       fuzz=0, flat=0, resolution=0)),
        (e.ABS_MT_TRACKING_ID, evdev.AbsInfo(value=-1, min=-1, max=65535, fuzz=0, flat=0, resolution=0)),
        (e.ABS_MT_POSITION_X,  evdev.AbsInfo(value=0, min=0, max=4096,    fuzz=0, flat=0, resolution=32)),
        (e.ABS_MT_POSITION_Y,  evdev.AbsInfo(value=0, min=0, max=3072,    fuzz=0, flat=0, resolution=32)),
    ],
    e.EV_SYN: [],
}


def find_device_by_name(name_fragment):
    for path in sorted(Path("/dev/input").glob("event*")):
        try:
            dev = InputDevice(str(path))
            if name_fragment.lower() in dev.name.lower():
                return dev
        except Exception:
            pass
    return None


def make_passthrough(src_dev):
    caps = src_dev.capabilities()
    caps.pop(e.EV_SYN, None)
    return UInput(
        caps,
        name=f"{src_dev.name} (gesture-bridge passthrough)",
        vendor=src_dev.info.vendor,
        product=src_dev.info.product,
        version=src_dev.info.version,
    )


def make_touchpad():
    return UInput(
        TOUCHPAD_CAPS,
        name="gesture-bridge-touchpad",
        version=0x1,
        input_props=[0x00, 0x02],  # INPUT_PROP_POINTER, INPUT_PROP_BUTTONPAD
    )


class GestureBridge:
    def __init__(self, trigger_keycode, mouse_dev, sensitivity, rate="off", control_socket=CONTROL_SOCKET):
        self.trigger = trigger_keycode
        self.mouse_dev = mouse_dev
        self.sensitivity = sensitivity
        self.holding = False
        self.pos_x = [float(x) for x, _ in TOUCH_SLOTS]
        self.pos_y = [float(y) for _, y in TOUCH_SLOTS]
        self.axis = None
        self.accum_x = 0.0
        self.accum_y = 0.0
        self.rate = rate
        self.refresh = 0.0
        self.pointer_refresh = 0.0
        self.pointer_captured = True
        self.context_seen = 0.0
        self.predictor = MotionPredictor()
        self.control_socket = Path(control_socket)
        self.buttons = set()
        self.dropped = False
        self.motion_reports = 0
        self.resampled_reports = 0
        self.prediction_wake = asyncio.Event()
        self.control_generation = 0
        self.preference_lock = asyncio.Lock()

        self.vmouse = make_passthrough(mouse_dev)
        log.info(f"passthrough mouse: {self.vmouse.device.path}")
        self.vpad = make_touchpad()
        log.info(f"virtual touchpad: {self.vpad.device.path}")

    def _motion(self, delta):
        dx, dy = delta
        if not (dx or dy):
            return False
        if dx:
            self.vmouse.write(e.EV_REL, e.REL_X, dx)
        if dy:
            self.vmouse.write(e.EV_REL, e.REL_Y, dy)
        self.vmouse.syn()
        return True

    def _settle(self):
        self._motion(self.predictor.settle())

    @property
    def effective_rate(self):
        return self.refresh if self.rate == "auto" else 0.0 if self.rate == "off" else float(self.rate)

    @property
    def resampling(self):
        # Do not downsample a mouse already reporting faster than the target.
        return (time.monotonic() - self.context_seen < 1 and not self.pointer_captured
                and self.pointer_refresh >= self.effective_rate - 1
                and self.effective_rate > 1.05 / self.predictor.period)

    def set_pointer_context(self, state):
        if state is None:
            self.context_seen = 0.0
        else:
            refresh, captured = state
            if not isinstance(captured, bool) or not math.isfinite(refresh) or not 0 <= refresh <= 2000:
                self.context_seen = 0.0
            else:
                self.pointer_refresh, self.pointer_captured = refresh, captured
                self.context_seen = time.monotonic()
        if not self.resampling:
            self._settle()
        self.prediction_wake.set()

    async def pointer_context_loop(self):
        loop = asyncio.get_running_loop()
        stopped = threading.Event()
        def deliver(state):
            if not stopped.is_set():
                loop.call_soon_threadsafe(self.set_pointer_context, state)
        try:
            while True:
                try:
                    await asyncio.to_thread(watch_pointer_context, deliver, stopped)
                except Exception as error:
                    log.debug("pointer context unavailable: %s", error)
                self.set_pointer_context(None)
                await asyncio.sleep(1)
        finally:
            stopped.set()

    def status(self):
        return {"mode": self.rate, "effective_hz": self.effective_rate,
                "resampling": self.resampling,
                "algorithm": "measured-interpolation", "buffer_ms": round(self.predictor.period * 1000, 2) if self.resampling else 0,
                "pointer_monitor_hz": self.pointer_refresh,
                "pointer_captured": self.pointer_captured,
                "context_available": time.monotonic() - self.context_seen < 1,
                "source_hz": round(1 / self.predictor.period, 1) if self.motion_reports > 2 else None,
                "motion_reports": self.motion_reports, "resampled_reports": self.resampled_reports}

    async def control(self, reader, writer):
        try:
            line = await asyncio.wait_for(reader.readline(), 1)
            request = json.loads(line)
            if not isinstance(request, dict):
                raise ValueError("control request must be an object")
            command = request["command"]
            if command not in ("on", "off", "status"):
                raise ValueError("unknown control command")
            if command != "status":
                rate = "off" if command == "off" else prediction_rate(request.get("rate", "auto"))
                self._settle()
                self.rate = rate
                self.prediction_wake.set()
                self.control_generation += 1
                generation = self.control_generation
                if rate == "auto":
                    await self.update_refresh()
                async with self.preference_lock:
                    if generation == self.control_generation:
                        await asyncio.to_thread(save_rate, rate)
            response = self.status()
        except (ValueError, TypeError, KeyError, OSError, asyncio.TimeoutError) as error:
            response = {"error": str(error)}
        try:
            writer.write((json.dumps(response) + "\n").encode())
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    async def update_refresh(self):
        try:
            refresh = await asyncio.to_thread(display_refresh_rate)
            if 24 <= refresh <= 2000:
                changed = abs(refresh - self.refresh) > .01
                self.refresh = refresh
                if not self.resampling:
                    self._settle()
                if changed:
                    self.prediction_wake.set()
        except Exception as error:
            log.debug("display refresh unavailable: %s", error)

    async def refresh_loop(self):
        while True:
            if self.rate == "auto":
                await self.update_refresh()
            await asyncio.sleep(2)

    async def prediction_loop(self):
        loop = asyncio.get_running_loop()
        deadline = loop.time()
        while True:
            hz = self.effective_rate
            if not self.resampling or self.predictor.last_time is None:
                if not self.resampling:
                    self._settle()
                self.prediction_wake.clear()
                await self.prediction_wake.wait()
                deadline = loop.time()
                continue
            interval = 1 / hz
            deadline = max(deadline + interval, loop.time())
            await asyncio.sleep(max(0, deadline - loop.time()))
            if self.resampling and not self.holding:
                if self._motion(self.predictor.tick(loop.time())):
                    self.resampled_reports += 1

    def packet(self, events, timestamp):
        dx = dy = 0
        saw_motion = False
        has_button = any(ev.type == e.EV_KEY and ev.code != self.trigger for ev in events)
        output = False
        forwarded = []
        for ev in events:
            if ev.type == e.EV_KEY and ev.code == self.trigger:
                self._settle()
                if ev.value == 1 and not self.holding:
                    self.holding = True
                    self._reset_gesture()
                    self._touches_down()
                elif ev.value == 0 and self.holding:
                    self.holding = False
                    self._touches_up()
                continue
            if ev.type == e.EV_REL and ev.code in (e.REL_X, e.REL_Y):
                dx += ev.value if ev.code == e.REL_X else 0
                dy += ev.value if ev.code == e.REL_Y else 0
                saw_motion = True
                continue
            # Preserve the original gesture-mode handling of scroll axes.
            if ev.type == e.EV_REL and self.holding:
                continue
            if ev.type == e.EV_KEY:
                if ev.value:
                    self.buttons.add(ev.code)
                else:
                    self.buttons.discard(ev.code)
            forwarded.append(ev)
            output = True
        if saw_motion:
            if self.holding:
                self._handle_movement(dx, dy)
            else:
                self.motion_reports += 1
                self.predictor.sample(dx, dy, timestamp, forward=False)
                delta = self.predictor.flush() if not self.resampling or has_button else (0, 0)
                if has_button:
                    self.predictor.settle()
                if self.resampling:
                    self.prediction_wake.set()
                for code, value in zip((e.REL_X, e.REL_Y), delta):
                    if value:
                        self.vmouse.write(e.EV_REL, code, value)
                        output = True
        elif has_button and self.resampling and not self.holding:
            # A click must use the latest measured position, not wait for a tick.
            for code, value in zip((e.REL_X, e.REL_Y), self.predictor.settle()):
                if value:
                    self.vmouse.write(e.EV_REL, code, value)
                    output = True
        # Flush position before a button so consumers click at the new location.
        for ev in forwarded:
            self.vmouse.write(ev.type, ev.code, ev.value)
        if output:
            self.vmouse.syn()

    def resync(self):
        self._settle()
        active = set(self.mouse_dev.active_keys()) - {self.trigger}
        for code in self.buttons - active:
            self.vmouse.write(e.EV_KEY, code, 0)
        for code in active - self.buttons:
            self.vmouse.write(e.EV_KEY, code, 1)
        self.buttons = active
        self.vmouse.syn()
        if self.holding:
            self.holding = False
            self._touches_up()

    def _reset_gesture(self):
        self.axis = None
        self.accum_x = 0.0
        self.accum_y = 0.0
        self.pos_x = [float(x) for x, _ in TOUCH_SLOTS]
        self.pos_y = [float(y) for _, y in TOUCH_SLOTS]

    def _touches_down(self):
        for i, (x, y) in enumerate(TOUCH_SLOTS):
            self.vpad.write(e.EV_ABS, e.ABS_MT_SLOT, i)
            self.vpad.write(e.EV_ABS, e.ABS_MT_TRACKING_ID, BASE_TRACKING_IDS[i])
            self.vpad.write(e.EV_ABS, e.ABS_MT_POSITION_X, x)
            self.vpad.write(e.EV_ABS, e.ABS_MT_POSITION_Y, y)
        self.vpad.write(e.EV_KEY, e.BTN_TOUCH, 1)
        self.vpad.write(e.EV_KEY, e.BTN_TOOL_TRIPLETAP, 1)
        self.vpad.syn()

    def _touches_move(self, dx, dy):
        for i in range(3):
            self.pos_x[i] = max(0, min(4096, self.pos_x[i] + dx * self.sensitivity))
            self.pos_y[i] = max(0, min(3072, self.pos_y[i] + dy * self.sensitivity))
            self.vpad.write(e.EV_ABS, e.ABS_MT_SLOT, i)
            self.vpad.write(e.EV_ABS, e.ABS_MT_POSITION_X, int(self.pos_x[i]))
            self.vpad.write(e.EV_ABS, e.ABS_MT_POSITION_Y, int(self.pos_y[i]))
        self.vpad.syn()

    def _touches_up(self):
        for i in range(3):
            self.vpad.write(e.EV_ABS, e.ABS_MT_SLOT, i)
            self.vpad.write(e.EV_ABS, e.ABS_MT_TRACKING_ID, -1)
        self.vpad.write(e.EV_KEY, e.BTN_TOUCH, 0)
        self.vpad.write(e.EV_KEY, e.BTN_TOOL_TRIPLETAP, 0)
        self.vpad.syn()

    def _handle_movement(self, dx, dy):
        if self.axis is None:
            self.accum_x += abs(dx)
            self.accum_y += abs(dy)
            if self.accum_x + self.accum_y >= LOCK_THRESHOLD:
                self.axis = 'x' if self.accum_x >= self.accum_y else 'y'
                log.info(f"axis locked: {self.axis}")
                if self.axis == 'x':
                    self._touches_move(self.accum_x * (1 if dx >= 0 else -1), 0)
                else:
                    self._touches_move(0, self.accum_y * (1 if dy >= 0 else -1))
        elif self.axis == 'x':
            self._touches_move(dx, 0)
        else:
            self._touches_move(0, dy)

    async def run(self):
        log.info(f"grabbing: {self.mouse_dev.name} ({self.mouse_dev.path})")
        # EVIOCSCLOCKID is per reader; use kernel timestamps on the asyncio clock.
        fcntl.ioctl(self.mouse_dev.fd, 0x400445a0, struct.pack("i", time.CLOCK_MONOTONIC))
        self.control_socket.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if self.control_socket.exists():
            raise RuntimeError(f"control socket already exists: {self.control_socket}")
        server = await asyncio.start_unix_server(self.control, path=str(self.control_socket), limit=4096)
        self.control_socket.chmod(0o600)
        workers = [asyncio.create_task(self.prediction_loop()), asyncio.create_task(self.refresh_loop()),
                   asyncio.create_task(self.pointer_context_loop())]
        grabbed = False
        try:
            self.mouse_dev.grab()
            grabbed = True
            self.resync()
            packet = []
            async for ev in input_events(self.mouse_dev):
                if ev.type == e.EV_SYN and ev.code == e.SYN_DROPPED:
                    packet.clear()
                    self.dropped = True
                    continue
                if ev.type == e.EV_SYN and ev.code == e.SYN_REPORT:
                    if self.dropped:
                        self.resync()
                        self.dropped = False
                    else:
                        self.packet(packet, ev.timestamp())
                    packet.clear()
                    continue
                if self.dropped:
                    continue
                packet.append(ev)
                if len(packet) > 1024:
                    raise RuntimeError("input packet exceeded event limit")
        finally:
            for worker in workers:
                worker.cancel()
            await asyncio.gather(*workers, return_exceptions=True)
            server.close()
            await server.wait_closed()
            self.control_socket.unlink(missing_ok=True)
            self._settle()
            if self.holding:
                self._touches_up()
            for code in self.buttons:
                self.vmouse.write(e.EV_KEY, code, 0)
            self.vmouse.syn()
            if grabbed:
                self.mouse_dev.ungrab()
            self.vmouse.close()
            self.vpad.close()


async def control_client(command, rate, socket):
    reader, writer = await asyncio.wait_for(asyncio.open_unix_connection(socket), 1)
    try:
        writer.write((json.dumps({"command": command, "rate": rate}) + "\n").encode())
        await writer.drain()
        response = json.loads(await asyncio.wait_for(reader.readline(), 3))
        if "error" in response:
            raise RuntimeError(response["error"])
        print(json.dumps(response, indent=2))
    finally:
        writer.close()
        await writer.wait_closed()


async def run_bridge(bridge):
    task = asyncio.create_task(bridge.run())
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, task.cancel)
    with contextlib.suppress(asyncio.CancelledError):
        await task


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--trigger", default="BTN_FORWARD")
    parser.add_argument("--mouse", default=None)
    parser.add_argument("--sensitivity", type=float, default=1.0)
    parser.add_argument("--list-devices", action="store_true")
    parser.add_argument("--prediction-hz", type=prediction_rate, default=None,
                        help="Prediction rate: auto follows highest active display refresh, off disables it")
    parser.add_argument("--control", choices=("on", "off", "status"))
    parser.add_argument("--control-socket", default=CONTROL_SOCKET)
    args = parser.parse_args()

    if args.control:
        if args.control != "status":
            print("Applying mouse prediction…", flush=True)
        try:
            asyncio.run(control_client(args.control, args.prediction_hz or "auto", args.control_socket))
        except (OSError, ValueError, RuntimeError, asyncio.TimeoutError) as error:
            parser.exit(1, f"mouse-predict: {error}\n")
        return

    if args.list_devices:
        for path in sorted(Path("/dev/input").glob("event*")):
            try:
                dev = InputDevice(str(path))
                print(f"{dev.path}: {dev.name}")
            except Exception:
                pass
        return

    if args.mouse:
        mouse_dev = InputDevice(args.mouse) if args.mouse.startswith("/dev/") else find_device_by_name(args.mouse)
    else:
        mouse_dev = find_device_by_name("MX Master")

    if mouse_dev is None:
        log.error("mouse not found, use --mouse")
        sys.exit(1)

    trigger_keycode = getattr(e, args.trigger, None)
    if trigger_keycode is None:
        log.error(f"unknown button: {args.trigger}")
        sys.exit(1)

    # Prediction is opt-in. Runtime choices persist separately from package defaults.
    rate = args.prediction_hz or "off"
    try:
        if args.prediction_hz is None:
            rate = prediction_rate(json.loads(settings_path().read_text())["rate"])
    except FileNotFoundError:
        pass
    except (OSError, ValueError, TypeError, KeyError) as error:
        log.warning("ignoring invalid prediction preference: %s", error)
    bridge = GestureBridge(trigger_keycode, mouse_dev, args.sensitivity, rate, args.control_socket)

    log.info(f"ready — hold {args.trigger} + move to swipe")
    asyncio.run(run_bridge(bridge))


if __name__ == "__main__":
    main()
