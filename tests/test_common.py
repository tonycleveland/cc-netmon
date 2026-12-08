"""Shared helpers and the heavy-test timing rules (measurement hygiene in CONTRIBUTING.md)."""
import sqlite3

import pytest

import common
import probe

T0 = 1_800_000_000.0


# ------------------------------------------------------------------ heavy-test timing
def test_heavy_tests_start_at_a_random_time():
    assert probe.first_delay("check_speed", 7200, rnd=lambda a, b: a) == 120
    assert probe.first_delay("check_speed", 7200, rnd=lambda a, b: b) == 7200
    assert probe.first_delay("check_backhaul", 60, rnd=lambda a, b: b) == 180  # at least 3 min
    assert probe.first_delay("check_state", 10) == 5
    assert probe.first_delay("check_dns", 60) == 60


def test_heavy_tests_drift_ten_percent():
    assert probe.next_delay("check_speed", 7200, rnd=lambda a, b: a) == pytest.approx(6480)
    assert probe.next_delay("check_speed", 7200, rnd=lambda a, b: b) == pytest.approx(7920)
    assert probe.next_delay("check_dns", 60, rnd=lambda a, b: b) == 60   # light tests don't drift


def test_busy_network_backoff_doubles_up_to_the_cap():
    every, cap = 7200, 12 * 3600
    now, backoff, waits = T0, None, []
    while True:
        go, until, backoff = probe.heavy_gate(now, every, T0, cap, "latency 80 ms", backoff)
        if go:
            break
        waits.append(round((until - now) / 60))
        now = until
    assert waits[:4] == [10, 20, 40, 80]          # minutes
    assert now == T0 + cap                        # runs anyway once 12 h have passed


def test_not_busy_or_backoff_off_runs_now():
    assert probe.heavy_gate(T0, 7200, T0, 43200, None, 1200) == (True, None, None)
    assert probe.heavy_gate(T0, 7200, T0, 0, "busy", None) == (True, None, None)


def test_backoff_cap_never_shorter_than_the_interval():
    # a 24 h interval with a 12 h cap: waits up to the interval, not the cap
    go, until, _ = probe.heavy_gate(T0 + 13 * 3600, 86400, T0, 43200, "busy", 10**9)
    assert not go and until == T0 + 86400


def add_pings(db, iface, target, start, end, rtt, step=1):
    db.executemany("INSERT INTO pings VALUES(?,?,?,?)",
                   [(t, iface, target, rtt(t) if callable(rtt) else rtt)
                    for t in range(int(start), int(end), step)])


def test_network_busy(db):
    now = T0 + 3600
    add_pings(db, "eth0", "1.1.1.1", now - 1000, now - 60, 12.0)
    add_pings(db, "eth0", "1.1.1.1", now - 60, now, 13.0)
    assert common.network_busy(db, now=now) is None
    db.execute("DELETE FROM pings WHERE ts >= ?", (now - 60,))
    add_pings(db, "eth0", "1.1.1.1", now - 60, now, 60.0)      # 5x normal latency
    assert "latency to 1.1.1.1 60 ms, normally 12 ms" == common.network_busy(db, now=now)
    # the backhaul test only looks at the router
    add_pings(db, "eth0", "gateway", now - 1000, now, 2.0)
    assert common.network_busy(db, now=now, targets=["gateway"]) is None


def test_network_busy_loss_and_ipv6_ignored(db):
    now = T0 + 3600
    add_pings(db, "eth0", "2606:4700:4700::1111", now - 60, now, None)   # IPv6 broken
    assert common.network_busy(db, now=now) is None
    add_pings(db, "eth0", "8.8.8.8", now - 60, now, lambda t: None if t % 20 == 0 else 15.0)
    assert common.network_busy(db, now=now).startswith("3 of 60 pings to 8.8.8.8 lost")


# ------------------------------------------------------------------ test windows
def test_test_windows_old_and_new_rows(db):
    db.execute("INSERT INTO speedtests(ts, ts_start) VALUES(?, ?)", (T0 + 100, T0 + 40))
    db.execute("INSERT INTO backhaul(ts, ts_start) VALUES(?, NULL)", (T0 + 1000,))
    assert common.test_windows(db) == [(T0 + 39, T0 + 105, "speed test"),
                                       (T0 + 930, T0 + 1005, "backhaul test")]


def test_merge_windows():
    assert common.merge_windows([(5, 10, "a"), (0, 6, "b"), (20, 30, "a")]) == [
        (0, 10, "b / a"), (20, 30, "a")]
    assert common.merge_windows([(0, 10, "a"), (10, 12, "a")]) == [(0, 12, "a")]


def test_windows_covers():
    w = common.Windows([(100, 200, "speed test")])
    assert w.covers(150, 190) == (100, 200, "speed test")
    assert w.covers(150, 204) is not None            # 5 s slack
    assert w.covers(150, 300) is None                # outlasted the test: a real outage
    assert w.covers(96, 120) is not None             # started just before it
    assert w.find(50) is None and w.find(250) is None


# ------------------------------------------------------------------ stuck Wi-Fi in data
def test_wifi_stuck_periods(db):
    add_pings(db, "eth0", "gateway", T0, T0 + 600, 1.0)
    add_pings(db, "wlan0", "gateway", T0, T0 + 600,
              lambda t: None if T0 + 100 <= t < T0 + 400 else 3.0)
    assert common.wifi_stuck_periods(db, "wlan0", T0, T0 + 600, 120) == [(T0 + 100, T0 + 399)]
    assert common.wifi_stuck_periods(db, "wlan0", T0, T0 + 600, 400) == []


def test_wifi_stuck_needs_the_cable_working(db):
    add_pings(db, "eth0", "gateway", T0, T0 + 600, lambda t: None if t >= T0 + 100 else 1.0)
    add_pings(db, "wlan0", "gateway", T0, T0 + 600, lambda t: None if t >= T0 + 100 else 3.0)
    assert common.wifi_stuck_periods(db, "wlan0", T0, T0 + 600, 120) == []


# ------------------------------------------------------------------ small helpers
def test_jitter():
    assert common.jitter([10, 12, 11, None, 15]) == pytest.approx((2 + 1 + 4) / 3)
    assert common.jitter([10]) is None and common.jitter([]) is None


@pytest.mark.parametrize("s,want", [(0, "0s"), (59.6, "1m 0s"), (61, "1m 1s"),
                                    (3600, "1h 0m"), (None, "0s"), (38160, "10h 36m")])
def test_fmt_dur(s, want):
    assert common.fmt_dur(s) == want


def test_link_is_slow():
    assert common.link_is_slow(100, "full") and common.link_is_slow(1000, "half")
    assert not common.link_is_slow(1000, "full") and not common.link_is_slow(None, None)


def test_arp_state(db):
    rows = [(T0 + i, "eth0", "192.168.4.1", 1.0) for i in range(10)]
    db.executemany("INSERT INTO arp(ts, iface, target, ms) VALUES(?,?,?,?)", rows)
    assert common.arp_state(db, "eth0", T0, T0 + 10) == "alive"
    db.execute("UPDATE arp SET ms = NULL")
    assert common.arp_state(db, "eth0", T0, T0 + 10) == "silent"
    assert common.arp_state(db, "eth0", T0 + 100, T0 + 200) is None   # too few checks


def test_role_defaults_and_auto_settings():
    conf = common.load_conf()
    assert set(common.ROLE_DEFAULTS["gateway"]) == set(common.ROLE_DEFAULTS["satellite"])
    assert common.probe_setting(conf, "speedtest_interval_min") == 120
    conf["general"]["role"] = "satellite"
    assert common.probe_setting(conf, "speedtest_interval_min") == 0
    assert common.probe_setting(conf, "backhaul_interval_min") == 60
    conf["probe"]["backhaul_interval_min"] = "30"
    assert common.probe_setting(conf, "backhaul_interval_min") == 30
    conf["general"]["role"] = "nonsense"
    assert common.role(conf) == "gateway"


README_ROWS = {  # README "Roles" table row -> ROLE_DEFAULTS key
    "Internet speed test": "speedtest_interval_min",
    "DNS timing": "dns_interval_s",
    "LAN device scan": "lan_scan_interval_min",
    "Backhaul throughput": "backhaul_interval_min",
    "DHCP server check": "dhcp_interval_min",
    "Own address lease": "lease_interval_s",
    "Router ARP check": "arp_interval_s",
}


def readme_cell_value(cell, key):
    """'Every 2 h' -> 120 (in the key's unit: _min or _s); 'Off...' / 'Acts as...' -> 0."""
    import re
    m = re.match(r"Every (\d+) (h|min|s)\b", cell.strip())
    if not m:
        return 0
    n, unit = int(m.group(1)), m.group(2)
    secs = n * {"h": 3600, "min": 60, "s": 1}[unit]
    return secs // 60 if key.endswith("_min") else secs


def test_readme_roles_table_matches_role_defaults():
    """CONTRIBUTING: the README "Roles" table must match ROLE_DEFAULTS."""
    import os
    from conftest import ROOT
    rows = {}
    for line in open(os.path.join(ROOT, "README.md"), encoding="utf-8"):
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        for label, key in README_ROWS.items():
            if len(cells) == 3 and cells[0].startswith(label):
                rows[key] = (cells[1], cells[2])
    assert set(rows) == set(README_ROWS.values()), "a Roles row is missing from README"
    for key, (gw, sat) in rows.items():
        assert readme_cell_value(gw, key) == common.ROLE_DEFAULTS["gateway"][key], key
        assert readme_cell_value(sat, key) == common.ROLE_DEFAULTS["satellite"][key], key


def test_every_event_kind_has_a_label():
    import re
    from conftest import ROOT
    import os
    kinds = set()
    for name in ("probe.py", "pinger.py"):
        src = open(os.path.join(ROOT, "ccmon", name), encoding="utf-8").read()
        kinds |= set(re.findall(r'event\("([a-z0-9_]+)"', src))
        kinds |= set(re.findall(r'INTO events\(ts_start,ts_end,kind,iface,detail\) "\s*"VALUES\(\?,\?,\?,\?,\?\)",\s*\([^,]+, [^,]+, "([a-z0-9_]+)"', src))
        kinds |= set(re.findall(r'kind = "([a-z0-9_]+)"', src))
    kinds |= {"internet_down", "gateway_down", "ipv6_down", "wifi_stuck", "wifi_reset",
              "wifi_recovered", "wifi_ipv6_lost", "ipv6_lost"}
    missing = sorted(k for k in kinds if k not in common.EVENT_LABELS)
    assert missing == []


# ------------------------------------------------------------------ peers, sysfs, schema
def test_peer_addr_uses_tailscale_and_caches(monkeypatch):
    common._peer_addrs.clear()
    calls = []

    def ts(cmd, timeout=30):
        calls.append(cmd)
        return (0, "100.76.152.61\n", "") if cmd[-1] == "cc-netmon-1" else (1, "", "no peer")
    monkeypatch.setattr(common, "run", ts)
    assert common.peer_addr("cc-netmon-1") == "100.76.152.61"
    assert common.peer_addr("cc-netmon-1:8080") == "100.76.152.61:8080"
    assert len(calls) == 1                             # cached
    assert common.peer_addr("127.0.0.1:8102") == "127.0.0.1:8102"   # already an address
    assert common.peer_addr("fd7a:115c::1") == "fd7a:115c::1"
    assert common.peer_addr("unknown-unit") == "unknown-unit"       # falls back to the name


def test_interfaces_from_sysfs(sysfs, monkeypatch):
    sysfs("eth0", operstate="up", speed=1000, duplex="full")
    sysfs("wlan0", operstate="dormant")
    monkeypatch.setattr(common, "wifi_configured", lambda conf: False)
    assert common.active_interfaces(common.load_conf()) == ["eth0"]   # no Wi-Fi saved yet
    monkeypatch.setattr(common, "wifi_configured", lambda conf: True)
    assert common.active_interfaces(common.load_conf()) == ["eth0", "wlan0"]
    assert common.iface_link_speed("eth0") == (1000, "full")
    assert common.iface_link_speed("wlan0") == (None, None)
    monkeypatch.setattr(common, "iface_ipv4", lambda iface: ("192.168.4.20", 24))
    assert common.iface_ready("eth0") and not common.iface_ready("wlan0")


def test_old_database_gets_new_columns(tmp_path):
    con = sqlite3.connect(tmp_path / "old.db")
    con.execute("CREATE TABLE speedtests(ts REAL, iface TEXT, down_mbps REAL, up_mbps REAL, "
                "ping_ms REAL, jitter_ms REAL, server TEXT, error TEXT)")
    con.execute("CREATE TABLE backhaul(ts REAL, peer TEXT, peer_ip TEXT, to_peer_mbps REAL, "
                "from_peer_mbps REAL, retransmits INTEGER, error TEXT)")
    con.execute("INSERT INTO speedtests(ts) VALUES(1)")
    common.migrate(con)
    common.migrate(con)                                # twice is harmless
    for t in ("speedtests", "backhaul"):
        assert "ts_start" in [r[1] for r in con.execute(f"PRAGMA table_info({t})")]
    assert con.execute("SELECT COUNT(*) FROM speedtests").fetchone()[0] == 1
