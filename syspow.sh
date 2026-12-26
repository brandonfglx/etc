#!/bin/bash

non_privileged=0
sudo_enabled=0

for opts in "$@"; do
    if [ "$opts" = "-h" ] || [ "$opts" = "--help" ]; then
        echo "Usage: syspow [-h | -v]"
        exit 0
    elif [ "$opts" = "-v" ] || [ "$opts" = "--version" ]; then
        echo "Copyright (c) 2026 brandonfglx and licensed under the MIT license"
        echo "syspow (view system power draw) v0.1"
        exit 0
    else
        echo "syspow: unknown option: $opts" >&2
        echo "Usage: syspow [-h | -v]" >&2
        exit 2
    fi
done

if ! sudo -n true 2>/dev/null; then
    non_privileged=1
    echo "[!] powermetrics requires sudo to view CPU, GPU, and ANE power draws."

    printf '[?] Temporarily activate sudo [y/N]: '
    read -r REPLY || true

    case "$REPLY" in
        y|Y|yes|Yes|YES)
            if sudo -v; then
                sudo_enabled=1
                echo ""
            else
                echo "[!] sudo authentication failed; skipping SoC power." >&2
            fi
            ;;
    esac
else
    sudo_enabled=1
fi

if [ $sudo_enabled -ne 0 ]; then
    echo "--- SoC Internal Power ---"
    # Explicit 1s sample window; the cpu_power sampler reports the CPU, GPU
    # and ANE rails (and their combined draw) on Apple silicon.
    soc_power=$(sudo powermetrics -n 1 -i 1000 --samplers cpu_power 2>/dev/null | grep -i "power")
    if [ -n "$soc_power" ]; then
        printf '%s\n' "$soc_power"
    else
        echo "[!] Unable to read SoC power from powermetrics." >&2
    fi

    # Remove sudo privileges if prompted by syspow
    if [ $non_privileged -ne 0 ]; then
        sudo -k
    fi
fi

echo ""
echo "--- Total System Power ---"

battery_data=$(ioreg -rw0 -c AppleSmartBattery 2>/dev/null)

# ioreg text output prints negative (discharging) currents as wrapped unsigned
# values near 2^64, so amperages are converted back as digit strings, never
# through floating point. Voltage*Amperage is only battery power (0 on AC when
# not charging), so total system draw comes from PowerTelemetryData.SystemLoad
# (mW) when available, falling back to SystemPowerIn, then to battery discharge.
total_info=$(printf '%s\n' "$battery_data" | awk '
function trimzeros(s) {
    while (length(s) > 1 && substr(s, 1, 1) == "0") s = substr(s, 2)
    return s
}
function gt_str(a, b) {
    if (length(a) != length(b)) return length(a) > length(b)
    return ("x" a) > ("x" b)
}
function sub_big(a, b,   ia, ib, borrow, da, db, d, out) {
    ia = length(a); ib = length(b); borrow = 0; out = ""
    while (ia >= 1) {
        da = substr(a, ia, 1) + 0
        db = (ib >= 1) ? substr(b, ib, 1) + 0 : 0
        d = da - db - borrow
        if (d < 0) { d += 10; borrow = 1 } else borrow = 0
        out = d out
        ia--; ib--
    }
    return trimzeros(out)
}
function signed_val(s,   mag) {
    if (s == "") return ""
    if (substr(s, 1, 1) == "-") {
        mag = trimzeros(substr(s, 2))
        return (mag == "0") ? "0" : "-" mag
    }
    s = trimzeros(s)
    if (gt_str(s, "9223372036854775807")) {
        mag = sub_big("18446744073709551616", s)
        return (mag == "0") ? "0" : "-" mag
    }
    if (gt_str(s, "2147483647") && !gt_str(s, "4294967295")) {
        mag = sub_big("4294967296", s)
        return (mag == "0") ? "0" : "-" mag
    }
    return s
}
function after_eq(s) {
    sub(/^[^=]*=[ ]*/, "", s)
    return s
}
match($0, /"Voltage" *= *[0-9]+/) {
    if (voltage == "") voltage = after_eq(substr($0, RSTART, RLENGTH))
}
match($0, /"Amperage" *= *-?[0-9]+/) {
    if (amperage == "") amperage = after_eq(substr($0, RSTART, RLENGTH))
}
match($0, /"InstantAmperage" *= *-?[0-9]+/) {
    if (instant == "") instant = after_eq(substr($0, RSTART, RLENGTH))
}
match($0, /"ExternalConnected" *= *(Yes|No)/) {
    if (external == "") external = after_eq(substr($0, RSTART, RLENGTH))
}
match($0, /"IsCharging" *= *(Yes|No)/) {
    if (charging == "") charging = after_eq(substr($0, RSTART, RLENGTH))
}
match($0, /"FullyCharged" *= *(Yes|No)/) {
    if (fully == "") fully = after_eq(substr($0, RSTART, RLENGTH))
}
match($0, /"SystemLoad" *= *-?[0-9]+/) {
    if (system_load == "") system_load = after_eq(substr($0, RSTART, RLENGTH))
}
match($0, /"SystemPowerIn" *= *-?[0-9]+/) {
    if (system_power_in == "") system_power_in = after_eq(substr($0, RSTART, RLENGTH))
}
END {
    volt = 0
    if (voltage ~ /^[0-9]+$/ && length(trimzeros(voltage)) <= 6) volt = voltage + 0

    amp_s = signed_val(amperage)
    inst_s = signed_val(instant)
    cur_s = ""
    if (amp_s != "" && amp_s != "0") cur_s = amp_s
    else if (inst_s != "") cur_s = inst_s
    else if (amp_s != "") cur_s = amp_s
    if (cur_s != "") {
        mag = cur_s; sub(/^-/, "", mag)
        if (length(mag) > 6) cur_s = ""
    }
    cur = (cur_s == "") ? 0 : cur_s + 0
    has_cur = (cur_s != "")

    load = 0
    if (system_load ~ /^[0-9]+$/ && length(trimzeros(system_load)) <= 7) load = system_load + 0
    pin = 0
    if (system_power_in ~ /^[0-9]+$/ && length(trimzeros(system_power_in)) <= 7) pin = system_power_in + 0

    if (external == "No") status = "Discharging"
    else if (external == "Yes" && (charging == "Yes" || cur > 0)) status = "Charging"
    else if (external == "Yes") status = "AC"
    else if (has_cur && cur < 0) status = "Discharging"
    else if (has_cur && cur > 0) status = "Charging"
    else status = "Unknown"

    source = "unknown"; watts = -1
    if (load > 0) { watts = load / 1000; source = "telemetry" }
    else if (pin > 0 && external != "No") { watts = pin / 1000; source = "adapter" }
    else if (volt > 0 && has_cur && cur != 0) {
        watts = volt * (cur < 0 ? -cur : cur) / 1000000
        source = (cur < 0) ? "battery_discharge" : "battery_charge"
    }
    printf "%s %s %s %.2f\n", status, source, (fully == "") ? "none" : fully, watts
}
')

read -r total_status total_source fully_charged total_watts <<< "$total_info"

if [ "$total_source" != "telemetry" ] && [ "$total_source" != "adapter" ] && \
   [ "$total_source" != "battery_discharge" ] && [ "$total_source" != "battery_charge" ]; then
    echo "Unknown: system power unavailable from battery telemetry"
    exit 1
fi

case "$total_status" in
    AC) total_label="AC Power" ;;
    *) total_label="$total_status" ;;
esac

total_note=""
if [ "$total_source" = "telemetry" ]; then
    if [ "$total_status" = "Charging" ]; then
        total_note=" (total system load)"
    elif [ "$total_status" = "AC" ] && [ "$fully_charged" = "Yes" ]; then
        total_note=" (battery fully charged)"
    fi
elif [ "$total_source" = "adapter" ]; then
    total_note=" (adapter input power)"
elif [ "$total_source" = "battery_charge" ]; then
    total_note=" (battery charging power only; total system power unavailable)"
fi

printf '%s: %s W%s\n' "$total_label" "$total_watts" "$total_note"
