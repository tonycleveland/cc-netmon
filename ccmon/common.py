"""Shared helpers for the Connected Craftsman network monitor (ccmon)."""
import configparser
import ipaddress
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
# Set by tools/simulate.py: report only the simulated data, never this machine's own
# network cards (on a Linux CI runner they would otherwise leak into the checks).
SIMULATED = bool(os.environ.get("CCMON_SIM"))
SYS_NET = "/sys/class/net"  # tests point this at a fake folder
VERSION_PATH = os.environ.get("CCMON_VERSION", os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "VERSION"))

DEFAULTS = {
    "general": {"customer": "Unassigned", "job_id": "", "site": "",
                "interfaces": "eth0,wlan0", "wifi_connection": "ccmon-wifi",
                "role": "gateway", "peers": ""},
    "ping": {"targets": "1.1.1.1,8.8.8.8", "outage_seconds": "3", "wifi_stuck_s": "120",
             "targets6": "2606:4700:4700::1111,2001:4860:4860::8888"},
    "probe": {"state_interval_s": "10", "dns_names": "microsoft.com,google.com",
              "dns_interval_s": "auto", "speedtest_interval_min": "auto",
              "lan_scan_interval_min": "auto", "backhaul_interval_min": "auto",
              "dhcp_interval_min": "auto", "lease_interval_s": "auto",
              "arp_interval_s": "auto", "busy_max_interval_h": "12"},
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
    ping_ms REAL, jitter_ms REAL, server TEXT, error TEXT, ts_start REAL);
CREATE TABLE IF NOT EXISTS dns(ts REAL, iface TEXT, name TEXT, server TEXT, ms REAL);
CREATE TABLE IF NOT EXISTS wifi(ts REAL, ssid TEXT, bssid TEXT, signal_dbm REAL,
    freq_mhz REAL, tx_mbps REAL);
CREATE TABLE IF NOT EXISTS devices(mac TEXT PRIMARY KEY, ip TEXT, vendor TEXT,
    first_seen REAL, last_seen REAL);
CREATE TABLE IF NOT EXISTS backhaul(ts REAL, peer TEXT, peer_ip TEXT, to_peer_mbps REAL,
    from_peer_mbps REAL, retransmits INTEGER, error TEXT, ts_start REAL);
CREATE TABLE IF NOT EXISTS dhcp(ts REAL, iface TEXT, server TEXT, server_mac TEXT,
    offered_ip TEXT, router TEXT, dns TEXT, lease_s REAL, ms REAL, error TEXT);
CREATE TABLE IF NOT EXISTS leases(ts REAL, iface TEXT, server TEXT, ip TEXT, lease_s REAL,
    expiry REAL);
CREATE TABLE IF NOT EXISTS arp(ts REAL, iface TEXT, target TEXT, ms REAL, macs TEXT);
CREATE INDEX IF NOT EXISTS arp_ts ON arp(ts);
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
"""
# Columns added after the first release: (table, column, type). connect() adds any
# that an older database is missing. `ts` stays the time a test finished.
ADDED_COLUMNS = (("speedtests", "ts_start", "REAL"), ("backhaul", "ts_start", "REAL"))


def migrate(con):
    for table, col, typ in ADDED_COLUMNS:
        cols = [r[1] for r in con.execute(f"PRAGMA table_info({table})")]
        if col not in cols:
            con.execute(f"ALTER TABLE {table} ADD COLUMN {col} {typ}")
    con.commit()

# Event kinds and their plain-language labels (used by dashboard and report)
EVENT_LABELS = {
    "internet_down": "Internet unreachable (gateway still up)",
    "gateway_down": "Router/gateway unreachable",
    "link_down": "Network cable / Wi-Fi link down",
    "link_speed_change": "Monitor's cable connection speed changed",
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
    "wifi_stuck": "Monitor's own Wi-Fi stopped passing traffic",
    "wifi_reset": "Monitor reset its own Wi-Fi",
    "wifi_recovered": "Monitor's own Wi-Fi working again",
    "ipv6_down": "Internet unreachable over IPv6 (IPv4 still working)",
    "ipv6_lost": "Network lost its IPv6 addresses",
    "ipv6_prefix_change": "Network's IPv6 address range changed",
    "wifi_ipv6_lost": "Wi-Fi lost its IPv6 addresses (the cable kept them)",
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
    # CCMON_UNIT / CCMON_NOW are set only by tools/replay_export.py, to show an
    # old export under its real unit name and as of the moment it was taken.
    return os.environ.get("CCMON_UNIT") or socket.gethostname()


def now():
    """Current time, or the frozen end of a replayed export (CCMON_NOW)."""
    return float(os.environ.get("CCMON_NOW") or time.time())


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
        # In WAL mode, NORMAL skips forcing every commit onto the SD card (far less
        # wear). A power cut can lose the last few seconds but can't corrupt the database.
        con.execute("PRAGMA synchronous=NORMAL")
        con.executescript(SCHEMA)
        migrate(con)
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


def sys_net(iface, name):
    """Contents of /sys/class/net/<iface>/<name>, stripped; None if it can't be read."""
    try:
        return open(os.path.join(SYS_NET, iface, name)).read().strip()
    except OSError:
        return None


# ------------------------------------------------------------------ command output
# Each reader below takes the text a command printed, so tests can feed it saved
# output (tests/fixtures/). The functions that run the commands call these.
def parse_ipv4(out):
    """`ip -4 -o addr show dev X` -> (address, prefix length) or (None, None)."""
    m = re.search(r"inet (\d+\.\d+\.\d+\.\d+)/(\d+)", out)
    return (m.group(1), int(m.group(2))) if m else (None, None)


def parse_gateway(out):
    """`ip -4 route show default dev X` -> router address or None."""
    m = re.search(r"via (\d+\.\d+\.\d+\.\d+)", out)
    return m.group(1) if m else None


def parse_ipv6_ranges(out):
    """`ip -6 -o addr show dev X scope global` -> sorted public ranges, e.g.
    ['2601:47:4000:ab::/64']. Private (fd00::) and documentation ranges don't count."""
    nets = set()
    for addr, plen in re.findall(r"inet6 ([0-9a-f:]+)/(\d+)", out):
        try:
            ip = ipaddress.ip_interface(f"{addr}/{plen}")
        except ValueError:
            continue
        if ip.ip.is_global:
            nets.add(str(ip.network))
    return sorted(nets)


def parse_iw_link(out):
    """`iw dev wlan0 link` -> {"bssid", "ssid", "signal", "freq", "tx"} (None when absent).
    "Not connected." gives all None."""
    g = lambda rx: (re.search(rx, out) or [None, None])[1]
    sig, freq, tx = g(r"signal: (-?\d+)"), g(r"freq: ([\d.]+)"), g(r"tx bitrate: ([\d.]+)")
    ssid = g(r"SSID: (.+)")
    return {"bssid": g(r"Connected to ([0-9a-f:]{17})"), "ssid": ssid.strip() if ssid else None,
            "signal": int(sig) if sig else None, "freq": float(freq) if freq else None,
            "tx": float(tx) if tx else None}


def iface_ipv4(iface):
    if SIMULATED:  # CCMON_SIM_IP = the simulated unit's wired address; Wi-Fi gets +100
        a, b, c, d = os.environ.get("CCMON_SIM_IP", "192.168.4.20").split(".")
        return f"{a}.{b}.{c}.{int(d) + (100 if iface.startswith('wl') else 0)}", 24
    return parse_ipv4(run(["ip", "-4", "-o", "addr", "show", "dev", iface])[1])


def iface_gateway(iface):
    if SIMULATED:
        return "192.168.4.1"
    return parse_gateway(run(["ip", "-4", "route", "show", "default", "dev", iface])[1])


def iface_ipv6(iface):
    """This unit's public IPv6 address ranges on `iface`, e.g. ['2601:47:4000:ab::/64'].
    Empty when the network doesn't hand out IPv6 (or not yet). Ranges, not addresses:
    devices rotate their own IPv6 address daily for privacy, the range stays put.
    Private (fd00::) and link-local addresses don't reach the internet, so they don't count."""
    if SIMULATED:
        return []
    return parse_ipv6_ranges(run(["ip", "-6", "-o", "addr", "show", "dev", iface, "scope",
                                  "global"])[1])


def is_v6(target):
    return ":" in (target or "")


FULL_SPEED_MBPS = 1000  # the Pi 5's port; anything less means a cable or port problem


def iface_link_speed(iface):
    """Negotiated wired speed and duplex, e.g. (1000, 'full'). (None, None) when the
    link is down or the interface has no fixed speed (Wi-Fi)."""
    if SIMULATED:
        return None, None
    try:
        speed, duplex = int(sys_net(iface, "speed")), sys_net(iface, "duplex")
    except (TypeError, ValueError):  # unreadable, or "-1"-style junk while the link is down
        return None, None
    return (speed, duplex) if speed > 0 else (None, None)


def link_is_slow(speed, duplex):
    return bool(speed) and (speed < FULL_SPEED_MBPS or duplex == "half")


def iface_ready(iface):
    """Link up and an IPv4 address assigned. For Wi-Fi: associated and has an address."""
    if sys_net(iface, "operstate") != "up":
        return False
    return bool(iface_ipv4(iface)[0])


def wifi_configured(conf):
    """wlan0 is only monitored once ccmon-wifi has created its connection."""
    name = conf["general"]["wifi_connection"]
    rc, out, _ = run(["nmcli", "-t", "-f", "NAME", "connection", "show"])
    return name in out.splitlines()


def active_interfaces(conf):
    result = []
    for iface in csv_list(conf["general"]["interfaces"]):
        if not os.path.exists(os.path.join(SYS_NET, iface)):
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


BUSY_WINDOW_S = 60          # look at this many seconds of the unit's own pings
BUSY_BASELINE_S = 15 * 60   # compare latency with the median of the 15 min before that
BUSY_LOST = 2               # this many lost pings to one target in the window = busy
BUSY_RTT_FACTOR, BUSY_RTT_MIN_MS = 2.0, 15.0  # latency at least 2x and +15 ms = busy


def network_busy(con, iface="eth0", now=None, targets=None):
    """Before a heavy test: does the network look busy or struggling right now?
    Uses only the pings this unit already records (optionally only `targets`, e.g.
    ["gateway"] for the backhaul test, which never leaves the LAN).
    Returns a plain reason, or None."""
    now = now or time.time()
    t0, tb = now - BUSY_WINDOW_S, now - BUSY_WINDOW_S - BUSY_BASELINE_S
    for (target,) in con.execute("SELECT DISTINCT target FROM pings WHERE iface=? AND ts>=? "
                                 "AND ts<=?", (iface, t0, now)).fetchall():
        if (targets and target not in targets) or is_v6(target):
            continue  # IPv6 can be broken for hours on its own: that isn't "busy"
        rows = [r[0] for r in con.execute("SELECT rtt_ms FROM pings WHERE iface=? AND target=? "
                                          "AND ts>=? AND ts<=?", (iface, target, t0, now))]
        lost = sum(1 for r in rows if r is None)
        if lost >= BUSY_LOST:
            return f"{lost} of {len(rows)} pings to {target} lost in the last minute"
        ok = sorted(r for r in rows if r is not None)
        base = sorted(r[0] for r in con.execute(
            "SELECT rtt_ms FROM pings WHERE iface=? AND target=? AND ts>=? AND ts<? "
            "AND rtt_ms IS NOT NULL", (iface, target, tb, t0)))
        if len(ok) < 10 or len(base) < 60:
            continue
        recent, normal = ok[len(ok) // 2], base[len(base) // 2]
        if recent >= normal * BUSY_RTT_FACTOR and recent >= normal + BUSY_RTT_MIN_MS:
            return f"latency to {target} {recent:.0f} ms, normally {normal:.0f} ms"
    return None


# ------------------------------------------------------------------ test windows
# The monitor's own speed and backhaul tests fill the link for a while, and its pings
# queue behind them. Pings inside a test window are kept but left out of loss and
# latency figures. Tests logged before 2026-12-07 have only a finish time (`ts`), so
# for those the window is estimated as 70 s before to 5 s after it.
TEST_BEFORE_S, TEST_AFTER_S = 70, 5


def test_windows(con, since=0):
    """[(start, end, kind)] for this unit's own speed and backhaul tests."""
    out = []
    for table, kind in (("speedtests", "speed test"), ("backhaul", "backhaul test")):
        for ts, t0 in con.execute(f"SELECT ts, ts_start FROM {table} WHERE ts>=?", (since,)):
            out.append(((t0 - 1) if t0 else ts - TEST_BEFORE_S, ts + TEST_AFTER_S, kind))
    return sorted(out)


def merge_windows(wins):
    """Sorted, non-overlapping [(start, end, kind)]."""
    out = []
    for a, b, k in sorted(wins):
        if out and a <= out[-1][1]:
            pa, pb, pk = out[-1]
            out[-1] = (pa, max(pb, b), pk if pk == k else f"{pk} / {k}")
        else:
            out.append((a, b, k))
    return out


class Windows:
    """Fast "is this time inside a window?" for a merged window list."""
    def __init__(self, wins):
        import bisect
        self.wins = merge_windows(wins)
        self.starts = [w[0] for w in self.wins]
        self._bisect = bisect.bisect_right

    def find(self, ts):
        i = self._bisect(self.starts, ts) - 1
        return self.wins[i] if i >= 0 and ts <= self.wins[i][1] else None

    def covers(self, t0, t1, slack=5):
        """The window an event from t0 to t1 lies inside (it didn't outlast it), or None."""
        w = self.find(t0) or self.find(t0 + slack)
        return w if w and t1 <= w[1] + slack else None


# ------------------------------------------------------------------ stuck Wi-Fi
def wifi_stuck_periods(con, iface, since, until, min_s, wired="eth0"):
    """Times the monitor's Wi-Fi looked connected but passed no traffic: no reply from
    the router over `iface` for at least `min_s` seconds while pings were still being
    sent (so the link looked up) and the wired connection reached the router fine.
    Same rule the pinger uses live; this finds it in recorded data too.
    Returns [(start, end)]."""
    rows = con.execute("SELECT ts, rtt_ms FROM pings WHERE iface=? AND target='gateway' "
                       "AND ts>=? AND ts<=? ORDER BY ts", (iface, since, until)).fetchall()
    cands, last_ok, last_row = [], None, None
    for ts, rtt in rows:
        if rtt is not None:
            if last_ok is not None and last_row is not None and last_row - last_ok >= min_s:
                cands.append((last_ok + 1, last_row))
            last_ok = ts
        last_row = ts
    if last_ok is not None and last_row is not None and last_row - last_ok >= min_s:
        cands.append((last_ok + 1, last_row))
    out = []
    for a, b in cands:
        n, ok = con.execute("SELECT COUNT(*), SUM(rtt_ms IS NOT NULL) FROM pings WHERE iface=? "
                            "AND target='gateway' AND ts BETWEEN ? AND ?", (wired, a, b)).fetchone()
        if n and n >= 0.5 * (b - a) and (ok or 0) >= 0.9 * n:
            out.append((a, b))
    return out


def jitter(rtts):
    """RFC 3550-style mean absolute difference between consecutive RTTs."""
    vals = [r for r in rtts if r is not None]
    if len(vals) < 2:
        return None
    return sum(abs(b - a) for a, b in zip(vals, vals[1:])) / (len(vals) - 1)


_peer_addrs = {}  # peer name -> (looked up at, Tailscale IP)
PEER_ADDR_TTL = 600


def peer_addr(peer):
    """The peer's Tailscale address, looked up from Tailscale itself rather than DNS.
    Many routers answer for device hostnames (cc-netmon-1 -> its LAN address), and if
    that answer wins, requests go over the LAN, where the firewall drops port 80.
    Keeps the last good answer; falls back to the name if Tailscale can't say."""
    host, sep, port = peer.rpartition(":") if peer.count(":") == 1 else (peer, "", "")
    try:
        ipaddress.ip_address(host)
        return peer  # already an address (simulation uses 127.0.0.1:port)
    except ValueError:
        pass
    hit = _peer_addrs.get(host)
    if not hit or time.time() - hit[0] > PEER_ADDR_TTL:
        rc, out, _ = run(["tailscale", "ip", "-4", host], timeout=5)
        ip = out.split()[0] if rc == 0 and out.split() else None
        if ip:
            hit = _peer_addrs[host] = (time.time(), ip)
    return f"{hit[1]}{sep}{port}" if hit else peer


def fetch_peer(peer, path, timeout=6):
    """GET JSON from another ccmon unit over Tailscale (by its Tailscale address)."""
    url = f"http://{peer_addr(peer)}{path}"
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return json.loads(r.read().decode())


def dumps(obj):
    return json.dumps(obj, default=str)
