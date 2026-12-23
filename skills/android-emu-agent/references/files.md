# File Transfer

> **Read this file when** you need to push or pull files to or from a device (shared storage or
> app-private storage), or to search for files on it.

All commands accept **either** `--device <serial>` **or** `--session <session_id>`. Local paths are
relative to the folder you run the command in, and `~` works.

## Shared Storage (sdcard)

```bash
# Push to /sdcard/Download/sample.json, the default place
android-emu-agent file push ./sample.json --device emulator-5554

# Push to a specific path
android-emu-agent file push ./sample.json --device emulator-5554 --remote /sdcard/Documents/sample.json

# Pull from shared storage
android-emu-agent file pull /sdcard/Download/sample.json --device emulator-5554
```

## App-Private Storage

This works for debuggable apps, and for every installed app if the device is rooted. Paths are
relative to the app's data folder.

```bash
# Push to files/config.json, the default place
android-emu-agent file app push com.example.app ./config.json --device emulator-5554

# Push to a specific place
android-emu-agent file app push com.example.app ./config.json --device emulator-5554 --remote shared_prefs/config.json

# Pull a file or a whole folder
android-emu-agent file app pull com.example.app files/ --device emulator-5554
```

- **Destination:** if `--remote` ends with `/` or names an existing folder, the file goes into it
  under its own name. Otherwise `--remote` is the new path.
- **Folders:** pushing a folder over an existing one replaces files with the same name and keeps the
  others.
- **Running app:** run `app force-stop` before you replace databases or preferences. A running app
  keeps its old copy in memory and can overwrite yours.

## Where Pulled Files Go

A pull prints the local path. Without `--local`, that is a new file or folder in
`~/.android-emu-agent/artifacts/files`. `--local <path>` replaces an existing file and merges into
an existing folder.

## Find and List Files

`file find` searches a folder tree, `file list` shows one folder. Both print path, type, size in
bytes, mode, uid:gid, and modification time in seconds since 1970. Shared storage works on every
device; `/data` needs root.

```bash
android-emu-agent file find /sdcard --name "*.json" --type file --max-depth 4 --device emulator-5554
android-emu-agent file list /sdcard/Download --device emulator-5554

# Rooted device
android-emu-agent file find /data/data/com.example.app --name "*.db" --type file --max-depth 6 --device emulator-5554
```

For the private files of a debuggable app on a device without root, use
`reliability run-as-ls com.example.app --path files/`.
