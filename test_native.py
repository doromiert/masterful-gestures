"""Opt-in Linux integration using unclassified, buttonless test devices only."""
import asyncio
import contextlib
import fcntl
import importlib.util
import json
import os
from pathlib import Path
import statistics
import struct
import subprocess
import tempfile
import time

import evdev
from evdev import ecodes as e

spec = importlib.util.spec_from_file_location("bridge", Path(__file__).with_name("gesture-bridge.py"))
b = importlib.util.module_from_spec(spec)
spec.loader.exec_module(b)


async def unclassified(path):
    await asyncio.sleep(.15)
    result = await asyncio.to_thread(subprocess.run, ["udevadm", "info", "-q", "property", "-n", path], capture_output=True, text=True, check=True)
    for kind in ("ID_INPUT_MOUSE=1", "ID_INPUT_TOUCHPAD=1", "ID_INPUT_KEYBOARD=1"):
        assert kind not in result.stdout, "refusing to inject through a desktop input device"


async def check(root):
    with evdev.UInput({e.EV_REL: [e.REL_X, e.REL_Y]}, name="masterful-prediction-test-source") as source:
        await unclassified(source.device.path)
        device = evdev.InputDevice(source.device.path)
        g = b.GestureBridge(e.BTN_FORWARD, device, 1, "off", str(root / "control.sock"))
        # This fixture tests uinput timing; compositor capture is tested separately.
        async def desktop_context():
            while True:
                g.set_pointer_context((240, False))
                await asyncio.sleep(.2)
        g.pointer_context_loop = desktop_context
        await unclassified(g.vmouse.device.path)
        observer = evdev.InputDevice(g.vmouse.device.path)
        fcntl.ioctl(observer.fd, 0x400445a0, struct.pack("i", time.CLOCK_MONOTONIC))
        running = asyncio.create_task(g.run())
        observed = []
        sent = []
        heartbeat = []

        async def collect():
            position = 0
            async for event in b.input_events(observer):
                if event.type == e.EV_REL and event.code == e.REL_X:
                    position += event.value
                if event.type == e.EV_SYN and event.code == e.SYN_REPORT:
                    observed.append((event.timestamp(), position))

        async def beat():
            last = time.monotonic()
            while True:
                await asyncio.sleep(.001)
                now = time.monotonic()
                heartbeat.append(now - last)
                last = now

        async def control(command, rate=240):
            reader, writer = await asyncio.open_unix_connection(str(root / "control.sock"))
            writer.write((json.dumps({"command": command, "rate": rate}) + "\n").encode())
            await writer.drain()
            result = json.loads(await reader.readline())
            writer.close()
            await writer.wait_closed()
            assert "error" not in result, result
            return result

        collector = asyncio.create_task(collect())
        ticker = asyncio.create_task(beat())
        try:
            for _ in range(50):
                if (root / "control.sock").exists():
                    break
                if running.done():
                    await running
                await asyncio.sleep(.01)
            phases = {}
            position = 0
            for mode in ["off", "on"]:
                await control(mode)
                start = len(observed)
                deadline = asyncio.get_running_loop().time() + .01
                for _ in range(80):
                    await asyncio.sleep(max(0, deadline - asyncio.get_running_loop().time()))
                    position += 48
                    timestamp = time.monotonic()
                    source.write(e.EV_REL, e.REL_X, 48)
                    source.syn()
                    sent.append((timestamp, position))
                    deadline += .008
                await asyncio.sleep(.04)
                phases[mode] = len(observed) - start
                positions = [p for _, p in observed[start:]]
                assert positions == sorted(positions), "generated a backwards correction during forward motion or stop"
                assert max(positions) == position, "overshot measured final position"
                if mode == "on":
                    sample_times = [t for t, _ in observed[start:]]
                    gaps = [(right - left) * 1000 for left, right in zip(sample_times, sample_times[1:])]
                assert observed[-1][1] == position, "speculative counts did not settle"
            status = await control("status")
            await control("off")
            latency = [(next(t for t, actual in observed if actual >= position) - timestamp) * 1000 for timestamp, position in sent]
            assert phases["off"] == 80, phases
            assert 140 < phases["on"] < 165, phases
            assert len(latency) == len(sent)
            assert statistics.median(gaps) > 3.5, gaps
            assert sum(gap < 2 for gap in gaps) <= 1, gaps
            assert max(latency[80:]) < 30, latency[80:]
            assert max(heartbeat) < .4
            return {"reports": phases, "physical_to_virtual_ms_median": statistics.median(latency),
                    "physical_to_virtual_ms_max": max(latency), "heartbeat_gap_ms_max": max(heartbeat) * 1000,
                    "passthrough_ms_median": statistics.median(latency[:80]),
                    "resampled_wait_ms_median": statistics.median(latency[80:]),
                    "resampled_gap_ms_median": statistics.median(gaps), "sub_2ms_gaps": sum(gap < 2 for gap in gaps),
                    "settled_distance": observed[-1][1], "expected_distance": position,
                    "source_hz_estimate": status["source_hz"], "status": status}
        finally:
            running.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await running
            for task in (collector, ticker):
                task.cancel()
            await asyncio.gather(collector, ticker, return_exceptions=True)
            observer.close()
            # A second reader can grab again after shutdown.
            device.grab()
            device.ungrab()
            device.close()
            assert not (root / "control.sock").exists()


if __name__ == "__main__":
    if os.environ.get("MASTERFUL_NATIVE_TEST") != "1":
        raise SystemExit("Set MASTERFUL_NATIVE_TEST=1 for the buttonless-device integration test")
    with tempfile.TemporaryDirectory(prefix="masterful-native-", dir="/tmp") as td:
        os.environ["HOME"] = td
        os.environ["XDG_CONFIG_HOME"] = td + "/.private/Config"
        print(json.dumps(asyncio.run(check(Path(td))), indent=2))
