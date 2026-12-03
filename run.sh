#!/bin/bash
# Run whisplay-xiaozhi.

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$SCRIPT_DIR"

# The Luckfox AIC8800 Wi-Fi can stay associated after the AP drops the client,
# leaving a stale DHCP route. Reassociate once before starting so the first OTA
# and WebSocket attempt does not wait for wpa_supplicant to notice.
ensure_luckfox_network() {
    [ -r /proc/device-tree/model ] || return 0
    tr -d '\0' </proc/device-tree/model | grep -qi "Luckfox Lyra Zero W" || return 0
    command -v wpa_cli >/dev/null 2>&1 || return 0
    command -v ip >/dev/null 2>&1 || return 0

    local gateway
    gateway=$(ip route 2>/dev/null | awk '/^default /{print $3; exit}')
    [ -n "$gateway" ] || return 0
    ping -c 1 -W 2 "$gateway" >/dev/null 2>&1 && return 0

    echo "Wi-Fi gateway $gateway unreachable; reassociating wlan0..."
    wpa_cli -i wlan0 reassociate >/dev/null 2>&1 || true
    local attempt
    for attempt in 1 2 3 4 5; do
        sleep 2
        if ping -c 1 -W 2 "$gateway" >/dev/null 2>&1; then
            echo "Wi-Fi gateway reachable again."
            return 0
        fi
    done
    echo "Wi-Fi gateway still unreachable; the app will keep retrying."
}

if [ -d "venv" ]; then
    source venv/bin/activate
    # Luckfox Lyra Zero W has no system BLAS/libopus; install.sh places them
    # in venv/lib. Only extend the loader path when those files are present so
    # Raspberry Pi keeps its normal system library lookup.
    if [ -f "venv/lib/libopenblas.so.0" ] || [ -f "venv/lib/libopus.so.0" ]; then
        export LD_LIBRARY_PATH="$SCRIPT_DIR/venv/lib${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
    fi
fi

ensure_luckfox_network

exec python3 main.py "$@"
