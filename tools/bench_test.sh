#!/bin/bash
# Bench test on a real Pi: break things on purpose, one at a time, and check that the
# monitor logs what it should. Covers what only hardware can show (the pinger, the
# probe, nmcli/iw, Wi-Fi resets, IPv6, the two-unit link). Run at home on an installed
# unit, before taking a new version on a job (about 15 minutes):
#
#   scp tools/bench_test.sh cc-netmon-1:
#   ssh cc-netmon-1 sudo bash bench_test.sh --yes [options]
#
# Options:
#   --yes                 don't ask first
#   --stuck               also test the stuck-Wi-Fi reset (adds ~6 min; --driver-reload ~11 min)
#   --driver-reload       let the stuck test run until the 3rd reset (driver reload)
#   --unplug              ask you to unplug and replug the network cable
#   --wifi-join SSID      join SSID with ccmon-wifi (password asked here, checked never
#                         to appear on any command line); replaces the saved Wi-Fi
#   --writes MIN          measure SD card writes for MIN minutes (no faults meanwhile)
#
# Faults are made with a temporary firewall table (inet ccmon_bench) that blocks only
# pings, or with nmcli; SSH and Tailscale keep working over the cable. Everything is
# undone when the script ends, even on Ctrl-C. The events it causes land in the current
# test's data, and alerts go to the unit's phone topic: start a new test afterwards.
set -uo pipefail
DB=/var/lib/ccmon/ccmon.db
YES=0; STUCK=0; DRIVER=0; UNPLUG=0; JOIN=""; WRITES=0
while [ $# -gt 0 ]; do case "$1" in
  --yes) YES=1; shift;; --stuck) STUCK=1; shift;; --driver-reload) STUCK=1; DRIVER=1; shift;;
  --unplug) UNPLUG=1; shift;; --wifi-join) JOIN="$2"; shift 2;; --writes) WRITES="$2"; shift 2;;
  *) echo "unknown option $1"; exit 2;; esac; done
[ "$(id -u)" = 0 ] || { echo "run with sudo"; exit 1; }
for s in ccmon-pinger ccmon-probe ccmon-web; do
  systemctl is-active --quiet "$s" || { echo "$s isn't running; install the unit first"; exit 1; }
done
command -v sqlite3 >/dev/null && command -v nft >/dev/null || { echo "needs sqlite3 and nft"; exit 1; }
if [ $YES = 0 ]; then
  echo "This makes outages on purpose: they're logged in the current test and alerted to"
  read -rp "the phone topic. Start a new test afterwards. Go ahead? [y/N] " a; [ "$a" = y ] || exit 1
fi

PASSN=0; FAILN=0; SKIPN=0; RESULTS=()
pass() { PASSN=$((PASSN + 1)); RESULTS+=("PASS  $*"); echo "  PASS  $*"; }
fail() { FAILN=$((FAILN + 1)); RESULTS+=("FAIL  $*"); echo "  FAIL  $*"; }
skip() { SKIPN=$((SKIPN + 1)); RESULTS+=("SKIP  $*"); echo "  SKIP  $*"; }
step() { echo; echo "==> $*"; }
q() { sqlite3 "$DB" "$1"; }
conf() { python3 -c "import sys;sys.path.insert(0,'/opt/ccmon/ccmon');from common import load_conf;print(load_conf()[sys.argv[1]][sys.argv[2]])" "$1" "$2"; }

WIFI_DOWN=0
cleanup() {
  nft delete table inet ccmon_bench 2>/dev/null
  [ $WIFI_DOWN = 1 ] && nmcli connection up ccmon-wifi >/dev/null 2>&1
  return 0
}
trap cleanup EXIT
trap 'exit 130' INT TERM
nft add table inet ccmon_bench
nft add chain inet ccmon_bench out '{ type filter hook output priority 0; }'
nft add chain inet ccmon_bench in '{ type filter hook input priority 0; }'
block() { nft add rule inet ccmon_bench "$@"; }
unblock() { nft flush chain inet ccmon_bench out; nft flush chain inet ccmon_bench in; }

# wait_event KIND IFACE SINCE TIMEOUT: wait for a closed event; prints "start|end"
wait_event() {
  local until=$(( $(date +%s) + $4 )) r
  while [ "$(date +%s)" -lt $until ]; do
    r=$(q "SELECT CAST(ts_start AS INT), CAST(ts_end AS INT) FROM events WHERE kind='$1' AND iface='$2' AND ts_start >= $3 - 10 AND ts_end IS NOT NULL AND ts_end > 0 ORDER BY id LIMIT 1")
    [ -n "$r" ] && { echo "$r"; return 0; }
    sleep 2
  done
  return 1
}
# check NAME KIND IFACE SINCE MIN_S MAX_S TIMEOUT
check() {
  local r a b
  if r=$(wait_event "$2" "$3" "$4" "$7"); then
    a=${r%%|*}; b=${r##*|}
    if [ $((b - a)) -ge "$5" ] && [ $((b - a)) -le "$6" ]; then pass "$1: $2 on $3, $((b - a)) s"
    else fail "$1: $2 on $3 lasted $((b - a)) s (expected $5-$6 s)"; fi
  else
    fail "$1: no closed $2 event on $3 within $7 s"
  fi
}

GW=$(ip -4 route show default dev eth0 | awk '/via/ {print $3; exit}')
T4=$(conf ping targets); T6=$(conf ping targets6)
HAS6=$(ip -6 -o addr show dev eth0 scope global | grep -cv " fd")
WIFI=0; nmcli -t -f NAME connection show --active | grep -qx ccmon-wifi && WIFI=1
echo "Unit $(hostname), router $GW, IPv6 on cable: $([ "$HAS6" -gt 0 ] && echo yes || echo no), Wi-Fi: $([ $WIFI = 1 ] && echo joined || echo off)"

step "Internet unreachable for 40 s (pings to ${T4} blocked on the cable)"
T=$(date +%s); block oifname eth0 ip daddr "{ $T4 }" icmp type echo-request drop
sleep 40; unblock
check "internet outage" internet_down eth0 "$T" 30 50 60

step "Router unreachable for 30 s (pings to $GW blocked on the cable)"
T=$(date +%s); block oifname eth0 ip daddr "$GW" icmp type echo-request drop
sleep 30; unblock
check "router outage" gateway_down eth0 "$T" 20 40 60
if q "SELECT 1 FROM events WHERE kind='internet_down' AND iface='eth0' AND ts_start >= $T" | grep -q 1; then
  fail "router outage also logged as an internet outage"
else
  pass "router outage not double-counted as an internet outage"
fi

step "IPv6-only outage for 40 s (pings to ${T6} blocked on the cable)"
if [ "$HAS6" -gt 0 ]; then
  T=$(date +%s); block oifname eth0 ip6 daddr "{ $T6 }" icmpv6 type echo-request drop
  sleep 40; unblock
  check "IPv6 outage" ipv6_down eth0 "$T" 30 50 60
else
  skip "IPv6 outage: this network has no IPv6"
fi

step "Wi-Fi disconnected for 40 s"
if [ $WIFI = 1 ]; then
  T=$(date +%s); WIFI_DOWN=1; nmcli connection down ccmon-wifi >/dev/null
  sleep 40; nmcli connection up ccmon-wifi >/dev/null; WIFI_DOWN=0
  check "Wi-Fi drop" link_down wlan0 "$T" 30 90 90
  # a few seconds of "router down" can be logged before the pinger's 5 s link check notices;
  # anything long enough to alert on would be wrong
  if q "SELECT 1 FROM events WHERE kind='gateway_down' AND iface='wlan0' AND ts_start >= $T AND ts_end - ts_start >= 10" | grep -q 1; then
    fail "Wi-Fi drop also logged as the router being down"
  else
    pass "Wi-Fi drop not blamed on the router"
  fi
else
  skip "Wi-Fi drop: no Wi-Fi joined (setup page, or --wifi-join)"
fi

step "Wi-Fi loses IPv6 while the cable keeps it (~90 s)"
if [ $WIFI = 1 ] && [ "$HAS6" -gt 0 ] && ip -6 -o addr show dev wlan0 scope global | grep -qv " fd"; then
  T=$(date +%s)
  block iifname wlan0 icmpv6 type nd-router-advert drop
  ip -6 addr flush dev wlan0 scope global
  sleep 90; unblock
  nmcli device reapply wlan0 >/dev/null 2>&1 || nmcli connection up ccmon-wifi >/dev/null
  check "Wi-Fi IPv6 lost" wifi_ipv6_lost wlan0 "$T" 50 200 120
else
  skip "Wi-Fi IPv6: needs Wi-Fi joined and IPv6 on both connections"
fi

if [ $STUCK = 1 ]; then
  # stuck after 120 s; resets right away, 2 min later, then 5 min later (that one reloads the driver)
  HOLD=270; [ $DRIVER = 1 ] && HOLD=570
  step "Monitor's own Wi-Fi stuck for $HOLD s (Wi-Fi pings blocked; it should reset itself)"
  if [ $WIFI = 1 ]; then
    T=$(date +%s); block oifname wlan0 icmp type echo-request drop  # DHCP still works, so reconnects succeed
    sleep $HOLD; unblock
    check "stuck Wi-Fi" wifi_stuck wlan0 "$T" 100 $((HOLD + 120)) 180
    N=$(q "SELECT COUNT(*) FROM events WHERE kind='wifi_reset' AND ts_start >= $T")
    WANT=2; [ $DRIVER = 1 ] && WANT=3
    [ "$N" -ge $WANT ] && pass "Wi-Fi reset $N times" || fail "Wi-Fi reset $N times (expected $WANT+)"
    if [ $DRIVER = 1 ]; then
      q "SELECT detail FROM events WHERE kind='wifi_reset' AND ts_start >= $T" | grep -q "driver reload" \
        && pass "driver reload ran" || fail "no driver reload"
    fi
    q "SELECT 1 FROM events WHERE kind='wifi_recovered' AND ts_start >= $T" | grep -q 1 \
      && pass "Wi-Fi recovered logged" || fail "no wifi_recovered event"
    q "SELECT detail FROM events WHERE kind='wifi_reset' AND ts_start >= $T" | grep -q "reconnect failed" \
      && fail "a reconnect failed (see the events list)"
  else
    skip "stuck Wi-Fi: no Wi-Fi joined"
  fi
fi

step "Cable speed and the linked unit"
SP=$(cat /sys/class/net/eth0/speed 2>/dev/null)
[ "${SP:-0}" -ge 1000 ] && pass "cable at $SP Mb/s" || fail "cable at ${SP:-?} Mb/s (check the cable/port)"
PEER=$(conf general peers | cut -d, -f1)
if [ -n "$PEER" ]; then
  OUT=$(runuser -u ccmon -- python3 -c "
import sys; sys.path.insert(0, '/opt/ccmon/ccmon')
from common import fetch_peer, peer_addr
print(peer_addr(sys.argv[1]), fetch_peer(sys.argv[1], '/api/info', timeout=8)['role'])" "$PEER" 2>&1)
  case "$OUT" in
    100.*" "gateway|100.*" "satellite) pass "reaches $PEER over Tailscale as the dashboard user ($OUT)";;
    *) fail "can't reach $PEER as the dashboard user: $OUT";;
  esac
else
  skip "linked unit: none set"
fi

if [ $UNPLUG = 1 ]; then
  step "Cable unplugged (you do this)"
  T=$(date +%s)
  read -rp "Unplug the network cable now, wait 20 s, plug it back in, then press Enter. " _
  check "cable unplugged" link_down eth0 "$T" 5 600 60
fi

if [ -n "$JOIN" ]; then
  step "Join Wi-Fi '$JOIN' with ccmon-wifi (password must never be on a command line)"
  read -rsp "Password for $JOIN: " PW; echo
  ( for _ in $(seq 600); do ps -eo args= ; sleep 0.1; done ) > /tmp/bench-ps.txt 2>/dev/null &
  WATCH=$!
  printf '%s\n' "$PW" | ccmon-wifi --stdin -- "$JOIN"; RC=$?
  kill $WATCH 2>/dev/null; wait $WATCH 2>/dev/null
  if [ -n "$PW" ] && grep -qF -- "$PW" /tmp/bench-ps.txt; then fail "password seen on a command line"
  else pass "password never on a command line"; fi
  rm -f /tmp/bench-ps.txt
  [ $RC = 0 ] && pass "joined $JOIN" || fail "ccmon-wifi exit $RC"
  F=$(nmcli -t -f NAME,FILENAME connection show | awk -F: '$1 == "ccmon-wifi" {print $2; exit}')
  if [ -n "$PW" ] && [ -f "$F" ]; then
    [ "$(grep -c '^psk=' "$F")" = 1 ] && pass "password saved once in the profile" || fail "profile psk lines: $(grep -c '^psk=' "$F")"
    [ "$(stat -c %a "$F")" = 600 ] && pass "profile file is root-only" || fail "profile mode $(stat -c %a "$F")"
  fi
  unset PW
fi

if [ "$WRITES" -gt 0 ]; then
  step "SD card writes over $WRITES min"
  DEV=$(lsblk -no pkname "$(findmnt -no source /)" 2>/dev/null); DEV=${DEV:-mmcblk0}
  S0=$(awk '{print $7}' "/sys/block/$DEV/stat"); sleep $((WRITES * 60))
  S1=$(awk '{print $7}' "/sys/block/$DEV/stat")
  MBH=$(( (S1 - S0) * 512 * 60 / WRITES / 1048576 ))
  pass "SD writes: about $MBH MB/hour (whole system, $DEV)"
fi

echo
echo "================ bench test: $PASSN passed, $FAILN failed, $SKIPN skipped"
printf '%s\n' "${RESULTS[@]}"
echo "Start a new test on the setup page before using this unit on a job."
[ $FAILN = 0 ]
