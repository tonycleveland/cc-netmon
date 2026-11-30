"""Shared helpers for the Connected Craftsman network monitor (ccmon)."""
import configparser
import json
import os
import re
import socket
import sqlite3
import subprocess
import threading
import time
import urllib.request

CONF_PATH = os.environ.get("CCMON_CONF", "/etc/ccmon/ccmon.conf")
DATA_DIR = os.environ.get("CCMON_DATA", "/var/lib/ccmon")
DB_PATH = os.path.join(DATA_DIR, "ccmon.db")
# Written by tools/package.sh, installed by install.sh to /opt/ccmon/VERSION
VERSION_PATH = os.environ.get("CCMON_VERSION", os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "VERSION"))

DEFAULTS = {
    "general": {"customer": "Unassigned", "job_id": "", "site": "",
                "interfaces": "eth0,wlan0", "wifi_connection": "ccmon-wifi",
                "role": "gateway", "peers": ""},
    "ping": {"targets": "1.1.1.1,8.8.8.8", "outage_seconds": "3"},
    "probe": {"state_interval_s": "10", "dns_names": "microsoft.com,google.com",
              "dns_interval_s": "auto", "speedtest_interval_min": "auto",
              "lan_scan_interval_min": "auto", "backhaul_interval_min": "auto",
              "dhcp_interval_min": "auto", "lease_interval_s": "auto",
              "arp_interval_s": "auto"},
    "alerts": {"ntfy_url": "https://ntfy.sh", "ntfy_topic": "",
               "min_outage_seconds": "10"},
    "web": {"port": "80"},
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS pings(ts REAL, iface TEXT, target TEXT, rtt_ms REAL);
CREATE INDEX IF NOT EXISTS pings_ts ON pings(ts);
CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY, ts_start REAL, ts_end REAL,
    kind TEXT, iface TEXT, detail TEXT);
CREATE INDEX IF NOT EXISTS events_ts ON events(ts_start);
CREATE TABLE IF NOT EXISTS speedtests(ts REAL, iface TEXT, down_mbps REAL, up_mbps REAL,
    ping_ms REAL, jitter_ms REAL, server TEXT, error TEXT);
CREATE TABLE IF NOT EXISTS dns(ts REAL, iface TEXT, name TEXT, server TEXT, ms REAL);
CREATE TABLE IF NOT EXISTS wifi(ts REAL, ssid TEXT, bssid TEXT, signal_dbm REAL,
    freq_mhz REAL, tx_mbps REAL);
CREATE TABLE IF NOT EXISTS devices(mac TEXT PRIMARY KEY, ip TEXT, vendor TEXT,
    first_seen REAL, last_seen REAL);
CREATE TABLE IF NOT EXISTS backhaul(ts REAL, peer TEXT, peer_ip TEXT, to_peer_mbps REAL,
    from_peer_mbps REAL, retransmits INTEGER, error TEXT);
CREATE TABLE IF NOT EXISTS dhcp(ts REAL, iface TEXT, server TEXT, server_mac TEXT,
    offered_ip TEXT, router TEXT, dns TEXT, lease_s REAL, ms REAL, error TEXT);
CREATE TABLE IF NOT EXISTS leases(ts REAL, iface TEXT, server TEXT, ip TEXT, lease_s REAL,
    expiry REAL);
CREATE TABLE IF NOT EXISTS arp(ts REAL, iface TEXT, target TEXT, ms REAL, macs TEXT);
CREATE INDEX IF NOT EXISTS arp_ts ON arp(ts);
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
"""

# Event kinds and their plain-language labels (used by dashboard and report)
EVENT_LABELS = {
    "internet_down": "Internet unreachable (gateway still up)",
    "gateway_down": "Router/gateway unreachable",
    "link_down": "Network cable / Wi-Fi link down",
    "ip_change": "Monitor's IP address changed",
    "gateway_change": "Default gateway changed",
    "gateway_mac_change": "Gateway hardware (MAC) changed",
    "dns_change": "DNS servers changed",
    "wifi_roam": "Wi-Fi roamed to a different access point",
    "new_device": "New device joined the network",
    "ip_conflict": "Two devices answering for one IP address",
    "dns_fail": "DNS lookups failing",
    "speedtest_fail": "Speed test failed",
    "backhaul_fail": "Backhaul throughput test failed",
    "dhcp_multi_server": "More than one device handing out addresses (DHCP)",
    "dhcp_no_answer": "Address server (DHCP) didn't answer",
    "dhcp_server_change": "Address server (DHCP) changed",
    "dhcp_lease_lost": "Monitor lost its network address",
    "dhcp_renew_late": "Monitor's address renewal overdue",
    "gateway_arp_conflict": "Two devices claim to be the router",
    "note": "Note",
}


ROLES = {
    "gateway": "At the main router",
    "satellite": "At a mesh satellite",
}
# "auto" settings resolve per role. Gateway owns the whole-network tests; the
# satellite owns the backhaul test and skips tests that would only duplicate
# the gateway unit (or load the backhaul it is trying to measure).
ROLE_DEFAULTS = {
    "gateway": {"dns_interval_s": 60, "speedtest_interval_min": 120,
                "lan_scan_interval_min": 10, "backhaul_interval_min": 0,
                "dhcp_interval_min": 15, "lease_interval_s": 30, "arp_interval_s": 10},
    "satellite": {"dns_interval_s": 0, "speedtest_interval_min": 0,
                  "lan_scan_interval_min": 0, "backhaul_interval_min": 60,
                  "dhcp_interval_min": 0, "lease_interval_s": 30, "arp_interval_s": 10},
}


def role(conf):
    r = conf["general"]["role"].strip().lower()
    return r if r in ROLES else "gateway"


def probe_setting(conf, key):
    v = conf["probe"][key].strip().lower()
    return float(ROLE_DEFAULTS[role(conf)][key]) if v in ("", "auto") else float(v)


def unit_name():
    return socket.gethostname()


def app_version():
    """Package version, e.g. 'v0.2.0-7-g4bdbab1 (2026-11-30 10:00)'."""
    try:
        return open(VERSION_PATH).read().strip() or "unknown"
    except OSError:
        return "dev (not installed from a bundle)"


def load_conf():
    cp = configparser.ConfigParser()
    cp.read_dict(DEFAULTS)
    cp.read(CONF_PATH)
    return cp


def csv_list(value):
    return [v.strip() for v in value.split(",") if v.strip()]


def connect(readonly=False):
    os.makedirs(DATA_DIR, exist_ok=True)
    if readonly and os.path.exists(DB_PATH):
        con = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=10)
    else:
        con = sqlite3.connect(DB_PATH, timeout=10)
        con.execute("PRAGMA journal_mode=WAL")
        con.executescript(SCHEMA)
        try:
            os.chmod(DB_PATH, 0o664)
        except OSError:
            pass
    con.row_factory = sqlite3.Row
    return con


def meta_get(con, key, default=None):
    row = con.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row[0] if row else default


def meta_set(con, key, value):
    con.execute("INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)", (key, str(value)))
    con.commit()


def run(cmd, timeout=30):
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return p.returncode, p.stdout, p.stderr
    except (subprocess.TimeoutExpired, FileNotFoundError) as e:
        return 1, "", str(e)


def iface_ipv4(iface):
    rc, out, _ = run(["ip", "-4", "-o", "addr", "show", "dev", iface])
    m = re.search(r"inet (\d+\.\d+\.\d+\.\d+)/(\d+)", out)
    return (m.group(1), int(m.group(2))) if m else (None, None)


def iface_gateway(iface):
    rc, out, _ = run(["ip", "-4", "route", "show", "default", "dev", iface])
    m = re.search(r"via (\d+\.\d+\.\d+\.\d+)", out)
    return m.group(1) if m else None


def wifi_configured(conf):
    """wlan0 is only monitored once ccmon-wifi has created its connection."""
    name = conf["general"]["wifi_connection"]
    rc, out, _ = run(["nmcli", "-t", "-f", "NAME", "connection", "show"])
    return name in out.splitlines()


def active_interfaces(conf):
    result = []
    for iface in csv_list(conf["general"]["interfaces"]):
        if not os.path.exists(f"/sys/class/net/{iface}"):
            continue
        if iface.startswith("wl") and not wifi_configured(conf):
            continue
        result.append(iface)
    return result


def fmt_dur(seconds):
    seconds = int(round(seconds or 0))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}h {m}m"
    if m:
        return f"{m}m {s}s"
    return f"{s}s"


def fmt_ts(ts):
    return time.strftime("%a %b %d %I:%M:%S %p", time.localtime(ts)) if ts else ""


def iface_label(iface):
    """Plain name for an interface, for alerts."""
    return "wired connection" if iface.startswith("eth") else "Wi-Fi connection"


def fmt_span(t0, t1):
    """'Sun Nov 29 11:42:58 AM to 11:44:33 AM' (date shown once when same day)."""
    same_day = time.strftime("%x", time.localtime(t0)) == time.strftime("%x", time.localtime(t1))
    end = time.strftime("%I:%M:%S %p", time.localtime(t1)) if same_day else fmt_ts(t1)
    return f"{fmt_ts(t0)} to {end}"


class Alerter:
    """Sends ntfy push alerts; queues them while the internet is down.

    Published as JSON (not HTTP headers) so titles can hold any character.
    The message body always says what happened on its own, because some phone
    notification views show only the body or cut the title short.
    """
    PRIORITY = {"min": 1, "low": 2, "default": 3, "high": 4, "max": 5}

    def __init__(self, conf):
        a = conf["alerts"]
        self.url = a["ntfy_url"].rstrip("/")
        self.topic = a["ntfy_topic"].strip()
        g = conf["general"]
        self.unit = unit_name()
        job = f"Job {g['job_id']}" if g["job_id"] else g["customer"]
        self.footer = f"Unit {self.unit} ({ROLES[role(conf)].lower()}) · {job}"
        self.queue = []
        self.lock = threading.Lock()
        if self.topic:
            threading.Thread(target=self._loop, daemon=True).start()

    def send(self, title, body, priority="default", tags="warning"):
        if not self.topic:
            return
        with self.lock:
            self.queue.append((f"{self.unit}: {title}", body, priority, tags, time.time()))

    def _loop(self):
        while True:
            with self.lock:
                pending = list(self.queue)
            for item in pending:
                title, body, prio, tags, queued = item
                if time.time() - queued > 60:
                    body += f"\n(Sent late: the monitor couldn't reach the internet at {fmt_ts(queued)}.)"
                msg = {"topic": self.topic, "title": title, "message": f"{body}\n\n{self.footer}",
                       "priority": self.PRIORITY.get(prio, 3), "tags": csv_list(tags),
                       "click": f"http://{self.unit}/"}
                req = urllib.request.Request(self.url, data=json.dumps(msg).encode(),
                                             headers={"Content-Type": "application/json"})
                try:
                    urllib.request.urlopen(req, timeout=10).read()
                    with self.lock:
                        self.queue.remove(item)
                except Exception:
                    break  # still offline; retry later
            time.sleep(15)


def arp_state(con, iface, t0, t1):
    """Did the router answer ARP while it ignored pings? 'alive' (>=80% of ARP checks
    answered), 'silent' (none answered), or None (mixed, or too few checks)."""
    rows = con.execute("SELECT ms FROM arp WHERE iface=? AND ts BETWEEN ? AND ?",
                       (iface, t0, t1)).fetchall()
    if len(rows) < 2:
        return None
    ok = sum(1 for r in rows if r[0] is not None)
    return "alive" if ok >= 0.8 * len(rows) else "silent" if ok == 0 else None


def jitter(rtts):
    """RFC 3550-style mean absolute difference between consecutive RTTs."""
    vals = [r for r in rtts if r is not None]
    if len(vals) < 2:
        return None
    return sum(abs(b - a) for a, b in zip(vals, vals[1:])) / (len(vals) - 1)


def fetch_peer(peer, path, timeout=6):
    """GET JSON from another ccmon unit over Tailscale (MagicDNS name or 100.x IP)."""
    url = f"http://{peer}{path}"
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return json.loads(r.read().decode())


def dumps(obj):
    return json.dumps(obj, default=str)
