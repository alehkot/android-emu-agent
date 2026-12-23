#!/usr/bin/env bash
# Build app.apk with the SDK's own tools, no Gradle. Usage: build.sh SDK_DIR OUT_DIR
set -euo pipefail

sdk=$1 out=$2
cd "$(dirname "${BASH_SOURCE[0]}")"
tools=$(ls -d "$sdk"/build-tools/* | sort -V | tail -1)
android_jar=$(ls "$sdk"/platforms/*/android.jar | sort -V | tail -1)

"$tools/aapt2" link -I "$android_jar" --manifest AndroidManifest.xml -o "$out/unsigned.apk"
javac -g -source 11 -target 11 -Xlint:-options -cp "$android_jar" -d "$out" MainActivity.java
"$tools/d8" --debug --min-api 26 --lib "$android_jar" --output "$out" \
  "$out/dev/androidemu/fixture/MainActivity.class"
(cd "$out" && zip -q unsigned.apk classes.dex)
"$tools/zipalign" -f 4 "$out/unsigned.apk" "$out/app.apk"
keytool -genkeypair -keystore "$out/key.jks" -storepass android -alias key -keyalg RSA -dname CN=test
"$tools/apksigner" sign --ks "$out/key.jks" --ks-pass pass:android "$out/app.apk"
