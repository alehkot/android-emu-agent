# Confirm emulator shutdown without probing other devices

After `adb emu kill` returned, shutdown confirmation used the full discovery path.
An unrelated device's metadata probe could delay a successful stop. A stalled ADB
scan could also outlast the nominal confirmation budget, because the deadline was
only checked after the scan returned.

Confirmation now checks for the requested serial in the same ADB device listing
without probing device metadata or reconciling unrelated caches. It clears only
the stopped target's cache entries and applies the existing deadline across
listing and polling. This confirms disappearance from ADB's connected-device
list, not OS-level process exit. The `adb emu kill` command, its own timeout,
startup serial selection, boot readiness and ordinary discovery are unchanged.
Any timeout in the ADB client itself before the confirmation deadline is not
relabeled. Cancelling the async scan does not forcibly stop an ADB worker thread.

References: [ADB device states](https://developer.android.com/tools/adb#devicestatus)
and [Python 3.11 asyncio timeouts](https://docs.python.org/3.11/library/asyncio-task.html#timeouts).

Starting development: [`477c8ca`](https://github.com/alehkot/android-emu-agent/commit/477c8caef6670cacb6d2500a3f29f1ef18d742d8),
Woodpecker #48. Upstream main: [`a1c8bfd`](https://github.com/alehkot/android-emu-agent/commit/a1c8bfdf645de9637e878b2fb33762eaf4b854ca),
Woodpecker #11.

The focused local harness used synthetic ADB and standard-library test adapters.
It exercised the stop call, an unrelated stalled probe, target disappearance on
the next poll, cache isolation, and both confirmation and underlying scan
timeouts. No live emulator, physical device, full local build or independent
review ran.
