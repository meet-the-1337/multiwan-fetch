#!/usr/bin/env bash
# ==============================================================================
# setup_routing.sh — let multiwan-fetch use every connection at once (Linux, root)
#
# 1. Turns on TCP BBR and larger socket buffers.
# 2. Adds one policy-routing table per connected interface, so traffic sent
#    from an interface's IP leaves through that interface's own gateway.
# Changes are runtime-only and are gone after a reboot.
# ==============================================================================

set -e
[ "$(id -u)" -eq 0 ] || { echo "Run as root: sudo $0"; exit 1; }

echo "[setup_routing] Applying TCP BBR and buffer settings..."
sysctl -q -w net.ipv4.tcp_congestion_control=bbr
sysctl -q -w net.core.default_qdisc=fq
sysctl -q -w net.ipv4.conf.all.rp_filter=2
sysctl -q -w net.ipv4.conf.default.rp_filter=2
sysctl -q -w net.core.rmem_max=33554432
sysctl -q -w net.core.wmem_max=33554432
sysctl -q -w net.core.netdev_max_backlog=250000
sysctl -q -w net.ipv4.tcp_rmem="4096 87380 33554432"
sysctl -q -w net.ipv4.tcp_wmem="4096 65536 33554432"
sysctl -q -w net.ipv4.tcp_window_scaling=1
sysctl -q -w net.ipv4.tcp_timestamps=1
sysctl -q -w net.ipv4.tcp_sack=1

# Keep USB-tethered phones from autosuspending mid-download
for dev in /sys/bus/usb/devices/*/power/control; do
    echo "on" > "$dev" 2>/dev/null || true
done

# Dynamic policy routing for all connected IPv4 interfaces
TABLE_ID=100
ip -j -br addr | python3 -c '
import sys, json, subprocess

data = json.load(sys.stdin)
table = 100

for item in data:
    ifname = item.get("ifname", "")
    operstate = item.get("operstate", "")
    if ifname == "lo" or operstate == "DOWN":
        continue
    for addr in item.get("addr_info", []):
        ip = addr.get("local", "")
        if "." in ip:
            # Query gateway
            r = subprocess.run(["ip", "route", "show", "dev", ifname], capture_output=True, text=True)
            gw = None
            for line in r.stdout.splitlines():
                if "default via" in line:
                    gw = line.split()[2]
                    break
            if gw:
                print(f"{ifname}|{ip}|{gw}|{table}")
                table += 10
            break
' | while IFS='|' read -r IFNAME IP GW TBL; do
    echo "  ⚡ Configuring $IFNAME ($IP) -> Gateway $GW via Table $TBL"
    sysctl -q -w "net.ipv4.conf.$IFNAME.rp_filter=2" 2>/dev/null || true
    ip link set "$IFNAME" txqueuelen 10000 2>/dev/null || true

    ip route flush table "$TBL" 2>/dev/null || true
    ip route add default via "$GW" dev "$IFNAME" table "$TBL"
    ip rule del from "$IP" table "$TBL" 2>/dev/null || true
    ip rule add from "$IP" table "$TBL" priority "$((1000 + TBL))"
done

ip route flush cache

echo "[setup_routing] Done. Each interface now routes its own traffic."
