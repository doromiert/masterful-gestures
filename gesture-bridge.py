#!/usr/bin/env python3
"""
gesture-bridge: hold a mouse button + move → 3-finger touchpad swipe.
"""

import argparse
import asyncio
import logging
import signal
import sys
from pathlib import Path

import evdev
from evdev import InputDevice, UInput, ecodes as e

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
log = logging.getLogger("gesture-bridge")

LOCK_THRESHOLD = 8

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
    def __init__(self, trigger_keycode, mouse_dev, sensitivity):
        self.trigger = trigger_keycode
        self.mouse_dev = mouse_dev
        self.sensitivity = sensitivity
        self.holding = False
        self.pos_x = [float(x) for x, _ in TOUCH_SLOTS]
        self.pos_y = [float(y) for _, y in TOUCH_SLOTS]
        self.axis = None
        self.accum_x = 0.0
        self.accum_y = 0.0

        self.vmouse = make_passthrough(mouse_dev)
        log.info(f"passthrough mouse: {self.vmouse.device.path}")
        self.vpad = make_touchpad()
        log.info(f"virtual touchpad: {self.vpad.device.path}")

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
        self.mouse_dev.grab()
        try:
            async for ev in self.mouse_dev.async_read_loop():
                if ev.type == e.EV_SYN:
                    self.vmouse.syn()
                    continue

                if ev.type == e.EV_KEY and ev.code == self.trigger:
                    if ev.value == 1 and not self.holding:
                        self.holding = True
                        self._reset_gesture()
                        self._touches_down()
                    elif ev.value == 0 and self.holding:
                        self.holding = False
                        self._touches_up()
                    continue

                if ev.type == e.EV_REL and self.holding:
                    dx = ev.value if ev.code == e.REL_X else 0
                    dy = ev.value if ev.code == e.REL_Y else 0
                    if dx or dy:
                        self._handle_movement(dx, dy)
                    continue

                self.vmouse.write(ev.type, ev.code, ev.value)

        finally:
            self.mouse_dev.ungrab()
            self.vmouse.close()
            self.vpad.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--trigger", default="BTN_FORWARD")
    parser.add_argument("--mouse", default=None)
    parser.add_argument("--sensitivity", type=float, default=1.0)
    parser.add_argument("--list-devices", action="store_true")
    args = parser.parse_args()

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

    bridge = GestureBridge(trigger_keycode, mouse_dev, args.sensitivity)

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, loop.stop)

    log.info(f"ready — hold {args.trigger} + move to swipe")
    loop.run_until_complete(bridge.run())


if __name__ == "__main__":
    main()
