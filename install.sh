#!/bin/bash
# Connected Craftsman network monitor - provisioning script.
# Run once on a fresh Raspberry Pi OS Lite (64-bit, Trixie) install, on your own
# network, with Ethernet plugged in:
#
#   sudo ./install.sh --tailscale-key tskey-auth-XXXX [--hostname cc-netmon-1] \
#        [--role gateway|satellite] [--peers cc-netmon-2] [--ntfy-topic my-secret-topic]
#
# Two-unit kit: give each a different name (in Raspberry Pi Imager or --hostname),
# the same --ntfy-topic, and point --peers at each other. Roles can be changed per job on the setup page.
#
# Without --tailscale-key it prints a login link instead.
#
# Updating: re-run with no options. It keeps the unit name, role, linked unit,
# alert topic and Tailscale login, but erases the current test's data.
set -euo pipefail
cd "$(dirname "$0")"

TSKEY=""; TOPIC=""; HOST=""; COUNTRY="US"; ROLE=""; PEERS="__keep__"  # re-running keeps the current role/peers unless given
while [ $# -gt 0 ]; do case "$1" in
  --tailscale-key) TSKEY="$2"; shift 2;;
  --ntfy-topic) TOPIC="$2"; shift 2;;
  --hostname) HOST="$2"; shift 2;;
  --wifi-country) COUNTRY="$2"; shift 2;;
  --role) ROLE="$2"; shift 2;;
  --peers) PEERS="$2"; shift 2;;
  *) echo "unknown option $1"; exit 2;; esac; done
[ "$(id -u)" = 0 ] || { echo "Run with sudo."; exit 1; }
# Without --hostname, keep the Pi's current name (set in Raspberry Pi Imager, or by
# an earlier install). Only the stock "raspberrypi" name is replaced.
if [ -z "$HOST" ]; then
  HOST=$(hostname)
  [ "$HOST" = raspberrypi ] && HOST="cc-netmon-1"
fi
grep -q aarch64 <(uname -m) || echo "Warning: expected 64-bit Raspberry Pi OS (aarch64)."

step() { echo; echo "==> $*"; }

step "Updating the OS (a few minutes)"
export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get -y full-upgrade
apt-get -y install python3-flask python3-waitress iputils-ping dnsutils arp-scan iw \
  sqlite3 curl nftables network-manager speedtest-cli ca-certificates iperf3 iputils-arping

step "Installing LibreSpeed CLI (open-source speed test)"
ARCH=arm64; [ "$(uname -m)" = x86_64 ] && ARCH=amd64
URL=$(curl -fsSL https://api.github.com/repos/librespeed/speedtest-cli/releases/latest \
  | grep -o "https://[^\"]*linux_${ARCH}\.tar\.gz" | head -1 || true)
if [ -n "$URL" ]; then
  T=$(mktemp -d); curl -fsSL "$URL" -o "$T/ls.tgz"; tar -xzf "$T/ls.tgz" -C "$T"
  install -m 755 "$T/librespeed-cli" /usr/local/bin/librespeed-cli; rm -rf "$T"
  echo "installed $(basename "$URL")"
else
  echo "LibreSpeed download failed; falling back to speedtest-cli."
fi

step "Installing Tailscale"
command -v tailscale >/dev/null || curl -fsSL https://tailscale.com/install.sh | sh
systemctl enable --now tailscaled

step "Hostname, Wi-Fi country, watchdog, logging limits"
hostnamectl set-hostname "$HOST"
# rewritten in place (same file), so this also works where /etc/hosts is a mount
HOSTS=$(sed "s/^127\.0\.1\.1.*/127.0.1.1\t$HOST/" /etc/hosts) && printf '%s\n' "$HOSTS" > /etc/hosts
raspi-config nonint do_wifi_country "$COUNTRY" 2>/dev/null || true
rfkill unblock wifi 2>/dev/null || true
mkdir -p /etc/systemd/system.conf.d /etc/systemd/journald.conf.d
printf '[Manager]\nRuntimeWatchdogSec=15\n' > /etc/systemd/system.conf.d/ccmon-watchdog.conf
printf '[Journal]\nSystemMaxUse=200M\n' > /etc/systemd/journald.conf.d/ccmon.conf
install -m 644 etc/90-ccmon.conf /etc/sysctl.d/90-ccmon.conf
sysctl --system >/dev/null
systemctl disable --now bluetooth 2>/dev/null || true

step "Installing the monitor"
id ccmon >/dev/null 2>&1 || useradd --system --no-create-home --shell /usr/sbin/nologin ccmon
mkdir -p /opt/ccmon /etc/ccmon /var/lib/ccmon/reports
rm -rf /opt/ccmon/ccmon && cp -r ccmon /opt/ccmon/
if [ -f VERSION ]; then install -m 644 VERSION /opt/ccmon/VERSION; else rm -f /opt/ccmon/VERSION; fi
install -m 755 bin/* /usr/local/bin/
install -m 644 etc/firewall.nft /etc/ccmon/firewall.nft
[ -f /etc/ccmon/ccmon.conf ] || install -m 644 etc/ccmon.conf /etc/ccmon/ccmon.conf
chown root:ccmon /var/lib/ccmon /var/lib/ccmon/reports; chmod 2775 /var/lib/ccmon /var/lib/ccmon/reports
if [ -z "$TOPIC" ]; then
  TOPIC=$(python3 -c "import sys;sys.path.insert(0,'/opt/ccmon/ccmon');from common import load_conf;print(load_conf()['alerts']['ntfy_topic'])")
  [ -n "$TOPIC" ] || TOPIC="cc-netmon-$(head -c 9 /dev/urandom | base64 | tr -dc 'a-zA-Z0-9' | tr 'A-Z' 'a-z')"
fi
python3 - "$TOPIC" <<'PY'
import configparser, sys
p = "/etc/ccmon/ccmon.conf"
c = configparser.ConfigParser(interpolation=None); c.read(p)
c["alerts"]["ntfy_topic"] = sys.argv[1]
with open(p, "w") as f: c.write(f)
PY
# A bad sudoers file can lock out sudo: check it under a name sudo ignores (it has a
# dot in it), then move it into place.
install -m 440 etc/sudoers-ccmon /etc/sudoers.d/ccmon.new
visudo -cf /etc/sudoers.d/ccmon.new >/dev/null \
  || { rm -f /etc/sudoers.d/ccmon.new; echo "sudoers check failed"; exit 1; }
mv /etc/sudoers.d/ccmon.new /etc/sudoers.d/ccmon
install -m 644 systemd/*.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now ccmon-firewall ccmon-web
systemctl enable ccmon-pinger ccmon-probe
systemctl enable --now ccmon-iperf
/usr/local/bin/ccmon-reset --yes --customer "Unassigned" --role "$ROLE" --peers "$PEERS"
ROLE_NOW=$(python3 -c "import sys;sys.path.insert(0,'/opt/ccmon/ccmon');from common import load_conf,role;c=load_conf();print(role(c), c['general']['peers'] or 'none')")

step "Connecting to Tailscale"
if [ -n "$TSKEY" ]; then
  tailscale up --auth-key="$TSKEY" --hostname="$HOST" --ssh
else
  tailscale status >/dev/null 2>&1 ||  # already signed in (an update): nothing to open
    echo "Open the link below on your phone/laptop to add this Pi to your Tailscale account:"
  tailscale up --hostname="$HOST" --ssh
fi

TSIP=$(tailscale ip -4 2>/dev/null | head -1 || true)
cat <<EOF

==================================================================
 Done. Reboot once to confirm everything starts on its own:  sudo reboot

 Unit: $HOST   role / linked unit: $ROLE_NOW
 Dashboard (over Tailscale):  http://$HOST/   or  http://$TSIP/
 SSH (over Tailscale):        ssh <your-user>@$HOST
 Phone alerts: install the ntfy app and subscribe to topic:
     $TOPIC
   (Anyone who knows the topic name can read the alerts. Keep it private.)

 IMPORTANT, in the Tailscale admin console (README "Tailscale access policy"):
  - The machine should carry the tag:netmon tag (use a tagged auth key, or
    Machines > this Pi > ... > Edit ACL tags). A tagged machine has key expiry
    off; otherwise choose "Disable key expiry", or remote access stops after
    about 180 days.
  - The access policy must let you reach tag:netmon (ports 80 and 22) and let
    tag:netmon reach tag:netmon on port 80, or the dashboard, SSH and the
    two-unit view won't work.
==================================================================
EOF
