#!/bin/bash
# Save real command output from a Pi, so the parser tests check the real formats.
#
#   scp tools/capture_fixtures.sh cc-netmon-1:
#   ssh cc-netmon-1 sudo bash capture_fixtures.sh [--with-speed]
#   scp cc-netmon-1:ccmon-capture-*.tgz .sim/
#   python tools/scrub_capture.py .sim/ccmon-capture-<...>.tgz
#
# The archive is raw: it holds MAC addresses, network names and the home's IPv6 range.
# Keep it in .sim/ (git-ignored). scrub_capture.py writes a scrubbed copy into
# tests/fixtures/pi/, which is what gets committed. Re-run after a Raspberry Pi OS
# update to catch a tool whose output changed.
# --with-speed also runs one speed test (uses real bandwidth for about a minute).
set -uo pipefail
[ "$(id -u)" = 0 ] || { echo "run with sudo"; exit 1; }
SPEED=0; [ "${1:-}" = "--with-speed" ] && SPEED=1
OUT=$(mktemp -d)/pi; mkdir -p "$OUT"
save() { local name=$1; shift; "$@" > "$OUT/$name" 2>&1 || true; echo "  $name ($(wc -l < "$OUT/$name") lines)"; }

GW=$(ip -4 route show default dev eth0 | awk '/via/ {print $3; exit}')
IP=$(ip -4 -o addr show dev eth0 | awk '{print $4}' | cut -d/ -f1 | head -1)
echo "Capturing from $(hostname) (router $GW)"
ping -c 1 -W 1 -I eth0 "$GW" >/dev/null 2>&1   # so the router is in the neighbour table

save ip4-addr.eth0.txt      ip -4 -o addr show dev eth0
save ip4-route.eth0.txt     ip -4 route show default dev eth0
save ip6-addr.eth0.txt      ip -6 -o addr show dev eth0 scope global
save ip-neigh.eth0.txt      ip neigh show "$GW" dev eth0
save nmcli-dns.eth0.txt     nmcli -g IP4.DNS device show eth0
save nmcli-dhcp4.eth0.txt   nmcli -t -f DHCP4 device show eth0
save dig.txt                dig -b "$IP" "@$GW" microsoft.com A +tries=1 +time=2
save arping.eth0.txt        arping -I eth0 -b -c 2 -w 3 "$GW"
save arp-scan.txt           arp-scan --interface eth0 --localnet --plain --retry=2
save ping4.txt              ping -n -D -O -c 5 -i 1 -W 1 -I eth0 1.1.1.1
if ip -6 -o addr show dev eth0 scope global | grep -qv " fd"; then
  save ping6.txt            ping -6 -n -D -O -c 5 -i 1 -W 1 -I eth0 2606:4700:4700::1111
fi
if [ -e /sys/class/net/wlan0 ]; then
  save nmcli-wifi-list.txt  nmcli -t -f SSID,SIGNAL,SECURITY device wifi list ifname wlan0 --rescan yes
  if iw dev wlan0 link | grep -q "Connected to"; then
    save iw-link.wlan0.txt  iw dev wlan0 link
    save ip6-addr.wlan0.txt ip -6 -o addr show dev wlan0 scope global
  fi
fi
if [ $SPEED = 1 ]; then
  command -v librespeed-cli >/dev/null && save librespeed.json librespeed-cli --json --source "$IP"
fi
PEER_IP=$(sqlite3 /var/lib/ccmon/ccmon.db "SELECT value FROM meta WHERE key LIKE 'peer_ip:%' LIMIT 1" 2>/dev/null)
if [ -n "$PEER_IP" ]; then
  save iperf3.json          iperf3 -c "$PEER_IP" -B "$IP" -t 3 -J
fi
{
  grep PRETTY_NAME /etc/os-release; uname -r
  nmcli --version; iw --version; ping -V; dig -v 2>&1; arp-scan --version 2>&1 | head -1
  arping -V 2>&1 | head -1; iperf3 --version | head -1
} > "$OUT/versions.txt" 2>&1

TGZ="ccmon-capture-$(hostname)-$(date +%Y%m%d-%H%M).tgz"
DEST=$(eval echo "~${SUDO_USER:-root}")
tar -czf "$DEST/$TGZ" -C "$(dirname "$OUT")" pi && chown "${SUDO_USER:-root}" "$DEST/$TGZ"
rm -rf "$(dirname "$OUT")"
echo "Saved $DEST/$TGZ (raw: keep it in .sim/, then run tools/scrub_capture.py on it)"
