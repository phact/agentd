#!/bin/sh
# Builds uidump.jar from UiDump.java. Needs the Android SDK (platform + build-tools) and a JDK.
set -e
cd "$(dirname "$0")"
SDK="${ANDROID_HOME:-$HOME/Library/Android/sdk}"
PLATFORM="$(ls -d "$SDK"/platforms/android-* | sort -V | tail -1)"
TOOLS="$(ls -d "$SDK"/build-tools/* | sort -V | tail -1)"
OUT="$(mktemp -d)"
javac -source 8 -target 8 -Xlint:-options -cp "$PLATFORM/android.jar" -d "$OUT" UiDump.java
"$TOOLS/d8" --min-api 26 --output "$OUT" "$OUT"/UiDump.class
(cd "$OUT" && zip -q -X uidump.jar classes.dex)
mv "$OUT/uidump.jar" uidump.jar
rm -rf "$OUT"
