# Keep the boot-readiness refresh focused on the target emulator

After ADB reports `sys.boot_completed=1` for the target, the daemon used to wait
for metadata probes of every newly listed device. A stalled probe on a different
device could therefore exhaust the target's readiness deadline. The final
readiness check now registers only the requested serial. If the emulator is
missing or cannot be registered, the daemon retries within the existing
monotonic budget instead of declaring it ready based on the boot property
alone. The timeout retains the last stage and observed context.

Ordinary discovery, cache eviction and non-restarting snapshot refresh stay
global. This change does not remove the shared ADB server dependency or change
initial AVD serial discovery, CLI/API parameters or the emulator boot deadline.
[Android's ADB documentation](https://developer.android.com/tools/adb#devicestatus)
distinguishes device connection from completed boot and documents multi-device
operation.

Starting development: [`6c43a4a`](https://github.com/alehkot/android-emu-agent/commit/6c43a4ab07968f172c4efb84fce23b1661c505d8),
Woodpecker #47. Upstream main: [`a1c8bfd`](https://github.com/alehkot/android-emu-agent/commit/a1c8bfdf645de9637e878b2fb33762eaf4b854ca),
Woodpecker #11.

Thirteen targeted test cases ran locally with a standard-library harness and
synthetic ADB/logging/pytest adapters, not the full pytest environment. They
cover the slow peer, absent target and recovery on the next scan; readiness
timeouts and cancellation; and unchanged global discovery, concurrent probes
and eviction. Reproduced both the false timeout and the false-ready result with
the starting manager before the fix. The final patch was self-reviewed; no
independent review, physical device, live emulator, or full local check ran.
