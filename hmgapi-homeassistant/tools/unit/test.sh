#!/bin/sh
set -e
HERE=$(cd "$(dirname "$0")" && pwd)
MOD=$(cd "$HERE/../.." && pwd)
T=$(mktemp -d); trap 'rm -rf "$T"' EXIT

javac --release 8 -Xlint:-options -d "$T" \
    "$HERE/org/json/JSONException.java" \
    "$HERE/org/json/JSONArray.java" \
    "$HERE/org/json/JSONObject.java" \
    "$MOD/app/java/dev/lemoyne/homeassistant/PinnedRoots.java" \
    "$MOD/app/java/dev/lemoyne/homeassistant/BinderClassResolver.java" \
    "$MOD/app/java/dev/lemoyne/homeassistant/HomeWifiDnsResolver.java" \
    "$MOD/app/java/dev/lemoyne/homeassistant/TlsHttpClient.java" \
    "$MOD/app/java/dev/lemoyne/homeassistant/TarGzArchive.java" \
    "$MOD/app/java/dev/lemoyne/homeassistant/DarkStandbyController.java" \
    "$MOD/app/java/dev/lemoyne/homeassistant/TelemetryRecorder.java" \
    "$MOD/app/java/dev/lemoyne/homeassistant/HaConfig.java" \
    "$MOD/app/java/dev/lemoyne/homeassistant/HomeWifiRoute.java" \
    "$MOD/app/java/dev/lemoyne/homeassistant/HaKeepAwakePolicy.java" \
    "$MOD/app/java/dev/lemoyne/homeassistant/HaWebSocketClient.java" \
    "$MOD/app/java/dev/lemoyne/homeassistant/Bvm02HandoffReader.java" \
    "$MOD/app/java/dev/lemoyne/homeassistant/Ig3ClimateController.java" \
    "$HERE/HaUnitTest.java"

java -cp "$T" dev.lemoyne.homeassistant.HaUnitTest
