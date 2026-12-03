# Masterful Gestures

Hold a mouse button while moving to emulate a three-finger swipe. Optional
resampling fills the gaps between physical mouse reports with interpolated
relative motion from measured positions. This works below the compositor, including games using relative input.

```sh
mouse-predict on                         # highest active GNOME display refresh
mouse-predict on --prediction-hz 240      # explicit prediction timer rate
mouse-predict status
mouse-predict off
```

Prediction starts off until enabled. The last choice persists in the user's
private XDG configuration. Automatic mode follows display refresh changes every
two seconds; on mixed-refresh systems it uses the highest active refresh, not
pointer location or variable-refresh frame timing. Motion is emitted on one
fixed-rate timer, rather than interleaving physical reports with predictions.
Interpolation is allowed only while the pointer is on a display at least as
fast as the selected timer (the highest active refresh in automatic mode) and
Mutter reports no active client pointer lock or confinement. On a240Hz+120Hz
setup it therefore runs only on the240Hz display. Entering a game capture or
crossing to the slower monitor flushes pending measured movement, then forwards
original input immediately. Releasing capture or returning restores smoothing.
The setting stays enabled while temporarily bypassed.

This needs the read-only `GetPointerContext` / `PointerContextChanged` interface
from ZenOS Mutter50.4. Missing, invalid or stale compositor state bypasses all
buffering. After upgrading Mutter, one GNOME relog is required; until then the
comparison window shows it is waiting for compositor support. No app-name or
fullscreen heuristic is used. Notifications dispatch in a worker thread; all
input/control processing stays responsive. The comparison window is available
as `mouse-control.py` and reports active, captured and other-monitor states.

A mouse already reporting faster than the target passes through without waiting.
Buttons and high-resolution scrolling are forwarded immediately; button packets
flush pending motion to preserve click position and responsiveness. The gesture
button suspends and settles resampling during swipes.

The resampler plays measured positions one source-report interval behind and
interpolates between them. At125Hz this is roughly8ms of buffering plus up to
one output tick (4.2ms at240Hz) before a measured position is fully delivered.
It never extrapolates beyond those positions, so stopping does not cause a
speculative backwards correction. Real reversals still reverse the cursor.
This trades prediction's lower latency for steadier motion; it cannot increase
the sensor's actual report rate. The command keeps its existing `mouse-predict`
name for compatibility. Counts settle exactly, and disabling flushes pending
measured movement immediately.

Earlier versions mixed physical and speculative updates, producing uneven
cadence. A single output clock fixed that timing, but human comparison then
reported overshoot/correction jitter. Regression tests reproduce the old
algorithm exceeding a128-count final position by16 counts. The current measured
interpolator generates no reverse correction in the same stop/deceleration
cases; cursor/game feel still needs a human comparison.

The existing service owns the physical device once, including while prediction
is off. Loss of input synchronization queries button state again. Signals cancel
the event loop cleanly, settle the estimator, release buttons and ungrab the
physical mouse. The control socket is user-owned and private under
`/run/masterful-gestures`; no world-writable device rule is added.

Tests:

```sh
python3 -m unittest -v test_prediction.py
MASTERFUL_NATIVE_TEST=1 python3 test_native.py
MASTERFUL_CONTEXT_TEST=1 dbus-run-session -- python3 test_context.py
```

The tests cover interpolation smoothness at several display rates, count conservation,
no speculative overshoot during stopping/deceleration, real reversals, buttons/scroll packet boundaries, gestures, lost-button
recovery and live control responsiveness. They require python-evdev.
The opt-in native test uses buttonless devices and refuses to emit through
devices classified as desktop mice, keyboards or touchpads. It verifies real
uinput delivery, timer updates, exact settled distance and shutdown ungrab.
