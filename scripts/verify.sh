#!/usr/bin/env bash
# Exercise acer-wmi-gaming against the EC and report what works.
# Read-only checks first; then a zone-colour write + read-back that restores
# the original colours (needs write access: root or the nitroctl group).
#   ./scripts/verify.sh            # read-only
#   sudo ./scripts/verify.sh -w    # also write/read-back test
set -uo pipefail

WRITE=0
[[ "${1:-}" == "-w" ]] && WRITE=1

pass=0 fail=0
ok()   { printf '  \033[32mPASS\033[0m %s\n' "$*"; pass=$((pass + 1)); }
bad()  { printf '  \033[31mFAIL\033[0m %s\n' "$*"; fail=$((fail + 1)); }
info() { printf '       %s\n' "$*"; }

DEV=""
for d in /sys/bus/wmi/drivers/acer-wmi-gaming/7A4DDFE7-*; do [[ -e "$d" ]] && DEV="$d"; done
if [[ -z "$DEV" ]]; then
    echo "acer-wmi-gaming is not bound. load it: sudo modprobe acer-wmi-gaming (or insmod the .ko)"
    exit 1
fi
echo "device: $(readlink -f "$DEV")"
echo "dmesg : $(dmesg 2>/dev/null | grep -i 'acer-wmi-gaming\|7A4DDFE7' | tail -1)"

echo "== read =="
for a in zone1 zone2 zone3 zone4 kb_effect operation_mode operation_mode_choices fan_mode \
         cpu_fan_speed gpu_fan_speed sensor_caps; do
    if [[ ! -e "$DEV/$a" ]]; then bad "$a (missing)"; continue; fi
    if v="$(cat "$DEV/$a" 2>&1)"; then ok "$a = $v"; else bad "$a: $v"; fi
done

H=""
for h in /sys/class/hwmon/hwmon*; do [[ "$(cat "$h/name")" == acer_nitro ]] && H="$h"; done
if [[ -n "$H" ]]; then
    for f in "$H"/temp*_input "$H"/fan*_input; do
        lbl="$(cat "${f%_input}_label" 2>/dev/null)"
        if v="$(cat "$f" 2>&1)"; then ok "hwmon $lbl = $v"; else bad "hwmon $lbl: $v"; fi
    done
else
    bad "hwmon acer_nitro not registered"
fi
if [[ -e /sys/firmware/acpi/platform_profile ]]; then
    ok "platform_profile = $(cat /sys/firmware/acpi/platform_profile) [$(cat /sys/firmware/acpi/platform_profile_choices)]"
fi

if [[ $WRITE -eq 1 ]]; then
    echo "== write / read-back (restored afterwards) =="
    declare -A orig
    for z in 1 2 3 4; do orig[$z]="$(cat "$DEV/zone$z")"; done
    for z in 1 2 3 4; do
        want=$(printf '%02x%02x%02x' $((z * 40)) $((255 - z * 40)) $((z * 20)))
        if printf '%s' "$want" > "$DEV/zone$z" 2>/dev/null && [[ "$(cat "$DEV/zone$z")" == "$want" ]]; then
            ok "zone$z write -> #$want read back"
        else
            bad "zone$z write #$want (got $(cat "$DEV/zone$z" 2>&1))"
        fi
    done
    sleep 1
    for z in 1 2 3 4; do printf '%s' "${orig[$z]}" > "$DEV/zone$z"; done
    info "restored zones: ${orig[*]}"
    if e="$(cat "$DEV/kb_effect")" && printf '%s\n' "$e" > "$DEV/kb_effect"; then
        ok "kb_effect rewrite '$e'"
    else
        bad "kb_effect rewrite"
    fi
    if m="$(cat "$DEV/operation_mode")" && printf '%s\n' "$m" > "$DEV/operation_mode"; then
        ok "operation_mode rewrite '$m'"
    else
        bad "operation_mode rewrite"
    fi
fi

echo
echo "result: $pass passed, $fail failed"
[[ $fail -eq 0 ]]
