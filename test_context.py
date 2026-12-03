"""Private-bus check of compositor notifications without touching human input."""
import importlib.util
import os
from pathlib import Path
import queue
import threading
import time
from gi.repository import Gio, GLib

assert os.environ.get('MASTERFUL_CONTEXT_TEST') == '1'
address = os.environ['DBUS_SESSION_BUS_ADDRESS']
assert '/run/user/' not in address, 'run this fixture under dbus-run-session'
spec = importlib.util.spec_from_file_location('bridge', Path(__file__).with_name('gesture-bridge.py'))
b = importlib.util.module_from_spec(spec)
spec.loader.exec_module(b)
bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
info = Gio.DBusNodeInfo.new_for_xml('''<node><interface name="org.gnome.Mutter.DisplayConfig">
<method name="GetPointerContext"><arg type="d" direction="out"/><arg type="b" direction="out"/></method>
<signal name="PointerContextChanged"><arg type="d"/><arg type="b"/></signal>
</interface></node>''')
state = (240.0, False)
unavailable = False

def method(connection, sender, path, interface, name, parameters, invocation):
    if unavailable:
        invocation.return_dbus_error('org.freedesktop.DBus.Error.UnknownMethod', 'old compositor')
    else:
        invocation.return_value(GLib.Variant('(db)', state))

registration = bus.register_object('/org/gnome/Mutter/DisplayConfig', info.interfaces[0], method, None, None)
owner = Gio.bus_own_name_on_connection(bus, 'org.gnome.Mutter.DisplayConfig', Gio.BusNameOwnerFlags.NONE, None, None)
received = queue.Queue()
stopped = threading.Event()
worker = threading.Thread(target=b.watch_pointer_context, args=(lambda s: received.put((time.monotonic(), s)), stopped, address))

def wait_for(expected, budget):
    start = time.monotonic()
    while time.monotonic() - start < budget:
        while GLib.MainContext.default().pending():
            GLib.MainContext.default().iteration(False)
        try:
            timestamp, value = received.get_nowait()
            if value == expected:
                return (timestamp - start) * 1000
        except queue.Empty:
            pass
        time.sleep(.001)
    raise AssertionError(('context notification timed out', expected))

worker.start()
try:
    wait_for(state, .4)
    delays = []
    for state in [(240.0, True), (240.0, False), (120.0, False), (240.0, False)]:
        bus.emit_signal(None, '/org/gnome/Mutter/DisplayConfig', 'org.gnome.Mutter.DisplayConfig',
                        'PointerContextChanged', GLib.Variant('(db)', state))
        delays.append(wait_for(state, .1))
    unavailable = True
    wait_for(None, .4)
    print({'context_changes': 4, 'signal_delivery_ms_max': max(delays), 'old_compositor_fails_closed': True})
finally:
    stopped.set()
    deadline = time.monotonic() + 1
    while worker.is_alive() and time.monotonic() < deadline:
        while GLib.MainContext.default().pending():
            GLib.MainContext.default().iteration(False)
        worker.join(.005)
    assert not worker.is_alive(), 'context worker failed to stop'
    Gio.bus_unown_name(owner)
    bus.unregister_object(registration)
