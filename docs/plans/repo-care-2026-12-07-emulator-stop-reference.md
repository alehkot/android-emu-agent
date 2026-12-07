# Explain what a successful emulator stop confirms

The bundled skill now distinguishes disappearance from the agent’s online ADB
list from process exit and host port release. The fixed-port launch note now
describes the online-emulator preflight, rather than implying that it checks the
full ADB table or whether both host ports are free. No command behavior changed.

Starting [development](https://github.com/alehkot/android-emu-agent/commit/e2456d6e0b77951bcae23298b86cef7f3da06944)
and [main](https://github.com/alehkot/android-emu-agent/commit/a1c8bfdf645de9637e878b2fb33762eaf4b854ca)
had exact matching Woodpecker reports #49 and #11. The bundled skill validator
passed before and after the edit. Four offline checks on the exact manager and
pinned ADB selection methods reproduced the documented distinction, including
a tracked serial that is offline. Self-reviewed; no live emulator, full local
build, real port check, or independent review.

Sources: [ADB states](https://developer.android.com/tools/adb#devicestatus),
[emulator port options](https://developer.android.com/studio/run/emulator-commandline),
and the [shutdown confirmation change](repo-care-2026-11-30-shutdown-confirmation.md).
