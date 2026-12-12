#!/system/bin/sh
# Non-root starter script invoked by hmgapid once sys.boot_completed=1 (or when enabled live).
# Defers cold-boot start past the 0..22 s Wireless AA/CarPlay connection runway.
if [ -r /proc/uptime ]; then
    read -r up _ < /proc/uptime
    up_s=${up%.*}
    if [ "${up_s:-0}" -lt 22 ]; then
        wait_s=$((22 - up_s))
        [ "$wait_s" -gt 0 ] && /system/bin/sleep "$wait_s"
    fi
fi
i=0
while [ "$i" -lt 30 ]; do
    if [ -d /data/data/dev.lemoyne.homeassistant ] || /system/bin/pm path dev.lemoyne.homeassistant >/dev/null 2>&1; then
        out=$(/system/bin/am startservice --user 0 -n dev.lemoyne.homeassistant/.HaService 2>&1)
        case "$out" in
            *Error*|*Exception*|*not\ exist*) ;;
            *) exit 0 ;;
        esac
    fi
    i=$((i + 1))
    /system/bin/sleep 2
done
/system/bin/am startservice --user 0 -n dev.lemoyne.homeassistant/.HaService
