#!/bin/sh
# Off-car HMG-API engine & APK structure verification for hmgapi-homeassistant.
set -e
M=$(cd "$(dirname "$0")" && pwd)
B=${HMGAPI_MOD_BUILD:?set HMGAPI_MOD_BUILD to the built mod (the out dir of bin/build-mod.sh)}
T=$(mktemp -d); trap 'rm -rf "$T"' EXIT
R=$T/root
. "${HMGAPI_SDK:?set HMGAPI_SDK to the unpacked mod SDK}/test/lib.sh"

sh "$M/tools/unit/test.sh"

mkdir -p "$R/system/onebin/neev_us" "$R/data/hmgapi/settings"
: > "$R/system/onebin/neev_us/featurexml.cfg"
printf 'ro.board.platform=tcc803x\nro.build.product=NEEV.USA.S5W_M.V011.005.260507\nro.mobis.onebindir=neev_us\n' > "$R/props.txt"
export HMGAPI_ONEBIN=neev_us HMGAPI_PRODUCT=NEEV.USA.S5W_M.V011.005.260507

check "built: HomeAssistant.apk exists" yes "$(test -f "$B/app/HomeAssistant.apk" && echo yes || echo no)"
DEX_STRINGS=$(unzip -p "$B/app/HomeAssistant.apk" classes.dex | strings)
for cls in \
    MainActivity \
    HaService \
    HaDaemon \
    BinderClassResolver \
    HaReceiver \
    HaConfig \
    HomeWifiRoute \
    HomeWifiDnsResolver \
    HaKeepAwakePolicy \
    HaWebSocketClient \
    VehicleController \
    TlsHttpClient \
    PinnedRoots \
    DarkStandbyController \
    TelemetryRecorder \
    Bvm02HandoffReader \
    Ig3ClimateController \
    TarGzArchive; do
    has "apk contains $cls" "Ldev/lemoyne/homeassistant/$cls;" "$DEX_STRINGS"
done
has "apk bundles HmgApi client" "Lhmgapi/client/HmgApi;" "$DEX_STRINGS"

for ic in icon.png icon_night.png icon_disabled.png icon_disabled_night.png; do
    check "launcher tile $ic exists" yes "$(test -f "$M/icons/$ic" && echo yes || echo no)"
done

check "hmgapi-homeassistant attributed to lemoyneiv" "lemoyneiv" \
    "$(python3 -c 'import json,sys; print(",".join(json.load(open(sys.argv[1]))["authors"]))' "$M/mod.json")"
check "hmgapi-homeassistant declares wifi.home=true" "True" \
    "$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get("wifi",{}).get("home"))' "$M/mod.json")"
check "SOS/eCall button untouched in mod.json" no \
    "$(grep -qi '"sos"' "$M/mod.json" && echo yes || echo no)"

install_mod "$B"
cp -r "$M/icons" "$M/svc" "$R/data/hmgapi/mods/hmgapi-homeassistant/"

eng plan
check "engine plan succeeds" 0 "$rc"
has "plan lists HomeAssistant.apk" "dev.lemoyne.homeassistant (app/HomeAssistant.apk)" "$out"
has "plan lists HaDaemon at boot" "service  hmgapi-homeassistant/daemon as root, at boot, restarted if it stops" "$out"
has "plan lists starter script at android" "service  hmgapi-homeassistant/starter as system, at android" "$out"
check "plan has zero problems" no "$(echo "$out" | grep -q '^problem ' && echo yes || echo no)"

eng apply
check "engine apply succeeds" 0 "$rc"
has "mod published as on" "1 of 1 mods on" "$out"
has "mod in public state.json" '"hmgapi-homeassistant"' "$(cat "$R/data/hmgapi/public/state.json")"
has "HomeAssistant USB folder registered in usb.txt" "hmgapi-homeassistant HomeAssistant" "$(cat "$R/data/hmgapi/state/usb.txt")"
has "daemon registered in services.txt" "hmgapi-homeassistant daemon root boot yes jar app/HomeAssistant.apk dev.lemoyne.homeassistant.HaDaemon" "$(cat "$R/data/hmgapi/state/services.txt")"
has "starter registered in services.txt" "hmgapi-homeassistant starter system android no script svc/start.sh -" "$(cat "$R/data/hmgapi/state/services.txt")"

for cmd in charge_door seat_heat seat_vent wheel_heat conditioning; do
    has "$cmd in commands.txt" "hmgapi-homeassistant $cmd" "$(cat "$R/data/hmgapi/state/commands.txt")"
done

# Verify Home Wi-Fi mode ("home hmgapi-homeassistant" -> HOME_GID 2951 so kernel blocks cellular)
mkdir -p "$R/system/etc/permissions" "$R/data/hmgapi/settings/allow"
printf '<permissions>\n    <feature name="com.hkmc.software.wifihotspot" />\n</permissions>\n' \
    > "$R/system/etc/permissions/com.hkmc.software.wifihotspot.xml"
: > "$R/data/hmgapi/settings/allow/home_wifi"
eng apply
check "engine apply with home_wifi succeeds" 0 "$rc"
has "mods-net.txt grants home mode" "home hmgapi-homeassistant" "$(cat "$R/data/hmgapi/state/mods-net.txt")"
has "service-gids.txt assigns HOME_GID 2951" "hmgapi-homeassistant 2951" "$(cat "$R/data/hmgapi/state/service-gids.txt")"

eng remove hmgapi-homeassistant
check "engine remove succeeds" 0 "$rc"
eng apply
check "apply after remove succeeds" 0 "$rc"
exit "$fail"
