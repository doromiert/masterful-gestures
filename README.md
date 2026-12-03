# Masterful Gestures

Hold a mouse button while moving to emulate a three-finger swipe. Optional
prediction fills the gaps between physical mouse reports with estimated relative
motion. This works below the compositor, including games using relative input.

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
That bounds motion waiting to one output interval (about4.2ms at240Hz). A mouse
already reporting faster than the target passes through without waiting.
Buttons and high-resolution scrolling are forwarded immediately; button packets
flush pending motion to preserve click position and responsiveness. The gesture
button suspends and settles prediction during swipes.

The estimator waits for consistent movement, predicts at most half a measured
report interval ahead, and corrects those speculative counts on subsequent
output ticks. After a stop it settles to the measured position within about
1.25 report intervals plus one timer interval. Sudden stops or turns can still
show a small correction: predictions cannot recover unmeasured sensor motion.
This does not change the sensor's actual report rate. Camera and cursor feel
need human acceptance; the earlier interleaved implementation caused a desktop
cursor ghost/trail reported by the user despite passing distance/error tests.

The existing service owns the physical device once, including while prediction
is off. Loss of input synchronization queries button state again. Signals cancel
the event loop cleanly, settle the estimator, release buttons and ungrab the
physical mouse. The control socket is user-owned and private under
`/run/masterful-gestures`; no world-writable device rule is added.

Tests:

```sh
python3 -m unittest -v test_prediction.py
MASTERFUL_NATIVE_TEST=1 python3 test_native.py
```

The tests cover positional error at several display rates, count conservation,
stop/reversal limits, buttons/scroll packet boundaries, gestures, lost-button
recovery and live control responsiveness. They require python-evdev.
The opt-in native test uses buttonless devices and refuses to emit through
devices classified as desktop mice, keyboards or touchpads. It verifies real
uinput delivery, timer updates, exact settled distance and shutdown ungrab.
