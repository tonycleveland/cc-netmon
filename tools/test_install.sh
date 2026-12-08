#!/bin/bash
# Install test: run install.sh twice in a fresh Debian Trixie container and check that
# the second run (an update) keeps the unit's settings. Used by the GitHub check:
#
#   bash tools/package.sh
#   docker run --rm --hostname raspberrypi -v "$PWD:/src:ro" debian:trixie bash /src/tools/test_install.sh
#
# A container has no systemd, Tailscale or Wi-Fi, so those commands are replaced with
# stand-ins that log what they were asked to do. Everything else is the real thing:
# apt packages, the ccmon user, files, permissions, sudoers, config, the database, and
# the dashboard answering on port 80. What this can't cover (services starting at
# boot, Tailscale login, nft rules loaded in a kernel) is in ccmon-bench (bin/ccmon-bench).
set -euo pipefail
LOG=/tmp/stubs.log
fail() { echo "FAIL: $*"; echo "--- stand-in log:"; cat "$LOG" 2>/dev/null; exit 1; }
pass() { echo "PASS: $*"; }

echo "==> Base packages a Raspberry Pi OS image already has"
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq sudo procps systemd iproute2 >/dev/null
printf '127.0.1.1\traspberrypi\n' >> /etc/hosts   # a fresh Pi image has this line

echo "==> Stand-ins for systemd, Tailscale, hostname and Pi tools"
mkdir -p /usr/local/sbin
stub() { printf '#!/bin/bash\necho "%s $*" >> %s\n%s\n' "$1" "$LOG" "${2:-exit 0}" > "/usr/local/sbin/$1"; chmod +x "/usr/local/sbin/$1"; }
stub systemctl
stub journalctl
stub raspi-config
stub rfkill
stub sysctl
stub hostnamectl '[ "$1" = set-hostname ] && echo "$2" > /etc/ccmon-test-hostname; exit 0'
stub hostname 'cat /etc/ccmon-test-hostname 2>/dev/null || echo raspberrypi'
stub tailscale 'case "$1" in ip) echo 100.64.0.10;; status) exit 0;; esac; exit 0'

echo "==> Unpack the bundle"
rm -rf /tmp/b && mkdir /tmp/b && tar -xzf /src/dist/ccmon-netmon.tar.gz -C /tmp/b
cd /tmp/b/ccmon

conf() { python3 -c "import configparser,sys; c=configparser.ConfigParser(interpolation=None); c.read('/etc/ccmon/ccmon.conf'); print(c[sys.argv[1]][sys.argv[2]])" "$1" "$2"; }

echo "==> First install (new unit)"
./install.sh --hostname cc-netmon-2 --role satellite --peers cc-netmon-1 \
  --ntfy-topic test-topic-123 --tailscale-key tskey-auth-test > /tmp/install1.log 2>&1 \
  || { tail -40 /tmp/install1.log; fail "first install exited non-zero"; }
pass "first install ran"

[ "$(hostname)" = cc-netmon-2 ] || fail "hostname not set"
grep -q "127.0.1.1	cc-netmon-2" /etc/hosts || fail "/etc/hosts not updated"
[ "$(conf general role)" = satellite ] || fail "role not set"
[ "$(conf general peers)" = cc-netmon-1 ] || fail "peers not set"
[ "$(conf alerts ntfy_topic)" = test-topic-123 ] || fail "alert topic not set"
id ccmon >/dev/null || fail "no ccmon user"
[ -f /opt/ccmon/ccmon/web.py ] && [ -f /opt/ccmon/VERSION ] || fail "app not copied"
for b in ccmon-reset ccmon-wifi ccmon-status ccmon-report ccmon-bench ccmon-capture; do
  [ -x "/usr/local/bin/$b" ] || fail "$b not installed"
done
[ "$(stat -c %a /etc/sudoers.d/ccmon)" = 440 ] || fail "sudoers file mode"
[ ! -e /etc/sudoers.d/ccmon.new ] || fail "sudoers staging file left behind"
visudo -c >/dev/null || fail "sudoers invalid"
sudo -l -U ccmon | grep -q "/usr/local/bin/ccmon-reset" || fail "ccmon can't run ccmon-reset"
sudo -l -U ccmon | grep -q "/usr/local/bin/ccmon-wifi" || fail "ccmon can't run ccmon-wifi"
sudo -l -U ccmon | grep -q "(ALL" && fail "ccmon may run more than the two tools"
[ "$(stat -c %G /var/lib/ccmon)" = ccmon ] || fail "data folder group"
python3 -c "import sqlite3; c=sqlite3.connect('/var/lib/ccmon/ccmon.db'); assert c.execute(\"SELECT value FROM meta WHERE key='test_start'\").fetchone()" \
  || fail "new test not started (no test_start)"
for u in ccmon-firewall ccmon-web ccmon-pinger ccmon-probe ccmon-iperf; do
  [ -f "/etc/systemd/system/$u.service" ] || fail "$u.service not installed"
  grep -q "systemctl enable.*$u" "$LOG" || fail "$u not enabled"
done
grep -q "tailscale up --auth-key=tskey-auth-test --hostname=cc-netmon-2 --ssh" "$LOG" || fail "tailscale not brought up"
[ -f /etc/sysctl.d/90-ccmon.conf ] || fail "ARP sysctls not installed"
pass "first install: files, user, sudoers, config, database, services"

echo "==> Service files"
# Only problems in our own files count; a container adds unrelated noise (no PID 1).
systemd-analyze verify /etc/systemd/system/ccmon-*.service > /tmp/verify.log 2>&1 || true
if grep -E "ccmon-[a-z]+\.service|is not executable|No such file" /tmp/verify.log; then
  fail "systemd-analyze verify found problems in the service files"
fi
pass "service files verify"

echo "==> Dashboard answers"
( cd /opt/ccmon/ccmon && python3 web.py > /tmp/web.log 2>&1 & )
for _ in $(seq 20); do curl -fs http://127.0.0.1/api/info > /tmp/info.json 2>/dev/null && break; sleep 0.5; done
grep -q '"role":"satellite"' /tmp/info.json || { cat /tmp/web.log; fail "dashboard not answering"; }
for p in / /report /setup /api/report /export.zip; do
  curl -fs -o /dev/null "http://127.0.0.1$p" || fail "$p failed"
done
pkill -f "python3 web.py" || true
pass "dashboard and report load"

echo "==> Change per-job settings the way the setup page does"
/usr/local/bin/ccmon-reset --yes --customer "Test Customer" --job 77 --site Office \
  --role gateway --peers cc-netmon-9 >/dev/null
[ "$(conf general role)" = gateway ] && [ "$(conf general peers)" = cc-netmon-9 ] \
  && [ "$(conf general job_id)" = 77 ] || fail "ccmon-reset didn't change role/peers/job"
pass "ccmon-reset changes role, peers and job"

echo "==> Second install (an update, no options)"
: > "$LOG"
./install.sh > /tmp/install2.log 2>&1 || { tail -40 /tmp/install2.log; fail "update exited non-zero"; }
[ "$(hostname)" = cc-netmon-2 ] || fail "update changed the hostname"
[ "$(conf general role)" = gateway ] || fail "update lost the role"
[ "$(conf general peers)" = cc-netmon-9 ] || fail "update lost the linked unit"
[ "$(conf alerts ntfy_topic)" = test-topic-123 ] || fail "update changed the alert topic"
grep -q "tailscale up --hostname=cc-netmon-2 --ssh" "$LOG" || fail "update didn't keep the Tailscale login"
grep -q "auth-key" "$LOG" && fail "update asked Tailscale for a new login"
visudo -c >/dev/null || fail "sudoers invalid after update"
[ "$(grep -c 127.0.1.1 /etc/hosts)" = 1 ] || fail "/etc/hosts has a duplicate line"
pass "update keeps hostname, role, linked unit, alert topic and Tailscale login"

echo "All install checks passed."
