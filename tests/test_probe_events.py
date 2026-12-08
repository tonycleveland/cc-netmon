"""The probe's event rules, fed fake readings one check at a time (no Pi needed).
Each test plays a short story: what the monitor sees, then which events and alerts
come out. The commands themselves are replaced; their output is tested in test_parsers."""
import pytest

import probe

R = "2601:47:4000:ab::/64"


@pytest.fixture
def pr(db, clock, alerts, monkeypatch):
    """The probe module wired to an empty database, a fake clock and collected alerts."""
    monkeypatch.setattr(probe, "con", db)
    monkeypatch.setattr(probe, "time", clock)
    monkeypatch.setattr(probe, "alerter", alerts)
    monkeypatch.setattr(probe, "active_interfaces", lambda conf: ["eth0", "wlan0"])
    for state in (probe.prev, probe.v6_missing, probe.last_speed, probe.lease_prev,
                  probe.dns_fail_streak):
        state.clear()
    probe.wifi_alerted.clear()
    return probe


def events(db, kind=None):
    rows = db.execute("SELECT kind, iface, ts_start, ts_end, detail FROM events ORDER BY id")
    return [dict(r) for r in rows if kind is None or r["kind"] == kind]


def st(ip6="", ip="192.168.4.20", link="up", **kw):
    return dict({"link": link, "ip": ip, "gw": "192.168.4.1", "gw_mac": "aa:bb:cc:00:00:01",
                 "dns": "192.168.4.1", "ip6": ip6}, **kw)


# ------------------------------------------------------------------ IPv6
def test_ipv6_lost_on_cable_after_three_checks(pr, db, clock, alerts):
    pr.check_ipv6("eth0", st(R))
    first_miss = clock.t + 10
    for _ in range(2):
        clock.sleep(10)
        pr.check_ipv6("eth0", st(""))
    assert events(db) == []                      # 2 missing checks: could just be slow
    clock.sleep(10)
    pr.check_ipv6("eth0", st(""))
    [e] = events(db)
    assert (e["kind"], e["ts_start"], e["ts_end"]) == ("ipv6_lost", first_miss, 0)
    assert alerts.titles() == ["Network lost its IPv6 addresses"]
    clock.sleep(10)
    pr.check_ipv6("eth0", st(R))                 # back: closed, no second alert
    assert events(db)[0]["ts_end"] == clock.t and len(alerts) == 1


def test_ipv6_never_used_stays_quiet(pr, db, alerts):
    for _ in range(10):
        pr.check_ipv6("eth0", st(""))
    assert events(db) == [] and alerts == []
    assert probe.meta_get(db, "ipv6:eth0") == ""  # "checked, not in use"


def test_ipv6_ignored_while_ipv4_is_down(pr, db):
    pr.check_ipv6("eth0", st(R))
    for _ in range(5):
        pr.check_ipv6("eth0", st("", ip=None))
    assert events(db) == []


def test_ipv6_range_change(pr, db):
    pr.check_ipv6("eth0", st(R))
    pr.check_ipv6("eth0", st("2601:47:4000:cd::/64"))
    [e] = events(db)
    assert e["kind"] == "ipv6_prefix_change" and e["detail"] == f"{R} -> 2601:47:4000:cd::/64"


def cycle(pr, eth6, wl6):
    pr.check_ipv6("eth0", st(eth6))
    pr.check_ipv6("wlan0", st(wl6, ip="192.168.4.120"))


def test_wifi_ipv6_lost_while_cable_keeps_it(pr, db, clock, alerts):
    cycle(pr, R, R)
    for _ in range(5):
        clock.sleep(10)
        cycle(pr, R, "")
    assert events(db) == []                      # Wi-Fi gets a minute (roaming)
    clock.sleep(10)
    cycle(pr, R, "")
    [e] = events(db)
    assert (e["kind"], e["iface"], e["ts_end"]) == ("wifi_ipv6_lost", "wlan0", 0)
    assert alerts.titles() == ["Wi-Fi lost its IPv6 addresses"]
    clock.sleep(10)
    cycle(pr, R, R)
    assert events(db)[0]["ts_end"] == clock.t


def test_wifi_ipv6_not_blamed_when_cable_lost_it_too(pr, db, alerts):
    cycle(pr, R, R)
    for _ in range(8):
        cycle(pr, "", "")
    assert [e["kind"] for e in events(db)] == ["ipv6_lost"]
    assert alerts.titles() == ["Network lost its IPv6 addresses"]


def test_wifi_ipv6_range_change_logged_from_cable_only(pr, db):
    cycle(pr, R, R)
    cycle(pr, "2601:47:4000:cd::/64", "2601:47:4000:cd::/64")
    assert [(e["kind"], e["iface"]) for e in events(db)] == [("ipv6_prefix_change", "eth0")]


# ------------------------------------------------------------------ cable speed
def test_slow_cable_alerts_once(pr, db, alerts, sysfs):
    sysfs("eth0", speed=1000, duplex="full")
    pr.check_link_speed("eth0")
    assert probe.meta_get(db, "link_speed:eth0") == "1000/full" and alerts == []
    sysfs("eth0", speed=100, duplex="full")
    for _ in range(3):
        pr.check_link_speed("eth0")
    assert [e["kind"] for e in events(db)] == ["link_speed_change"]
    assert alerts.titles() == ["Cable connected at only 100 Mb/s"]
    sysfs("eth0", speed=-1, duplex="unknown")    # unplugged: keep the last speed
    pr.check_link_speed("eth0")
    sysfs("eth0", speed=1000, duplex="full")
    pr.check_link_speed("eth0")
    assert len(events(db)) == 2 and len(alerts) == 1


def test_half_duplex_counts_as_slow(pr, alerts, sysfs):
    sysfs("eth0", speed=1000, duplex="half")
    pr.check_link_speed("eth0")
    assert alerts.titles() == ["Cable connected at only 1000 Mb/s"]


# ------------------------------------------------------------------ own address lease
def test_lease_renewal_late_then_lost(pr, db, clock, alerts, sysfs, monkeypatch):
    sysfs("eth0", operstate="up")
    sysfs("wlan0", operstate="down")
    lease = {"expiry": clock.t + 3600, "lease_s": 3600.0, "server": "192.168.4.1",
             "ip": "192.168.4.20"}
    cur = {"eth0": dict(lease), "wlan0": None}
    monkeypatch.setattr(probe, "read_lease", lambda iface: dict(cur[iface]) if cur[iface] else None)
    pr.check_lease()
    assert db.execute("SELECT COUNT(*) FROM leases").fetchone()[0] == 1
    clock.sleep(1800 + 300)                      # due at half the lease; 5 min late is in
    pr.check_lease()                             # the slack (10% of the lease = 6 min)
    assert events(db) == []
    clock.sleep(120)
    pr.check_lease()
    pr.check_lease()
    assert [e["kind"] for e in events(db)] == ["dhcp_renew_late"]   # once
    cur["eth0"]["expiry"] = clock.t + 3600       # renewed
    pr.check_lease()
    assert db.execute("SELECT COUNT(*) FROM leases").fetchone()[0] == 2
    cur["eth0"] = None                           # lease gone, link still up
    pr.check_lease()
    assert events(db)[-1]["kind"] == "dhcp_lease_lost"
    assert alerts.titles() == ["Monitor lost its network address"]


def test_lease_gone_with_link_down_is_not_lost(pr, db, sysfs, monkeypatch, clock):
    sysfs("eth0", operstate="down")
    sysfs("wlan0", operstate="down")
    seq = [{"expiry": clock.t + 3600, "lease_s": 3600.0, "server": "s", "ip": "i"}, None]
    monkeypatch.setattr(probe, "read_lease", lambda iface: seq[0] if iface == "eth0" else None)
    pr.check_lease()
    seq.pop(0)
    pr.check_lease()
    assert events(db) == []


# ------------------------------------------------------------------ link, router, roam
@pytest.fixture
def states(pr, monkeypatch):
    """Feed check_state() a reading per interface: states["wlan0"] = st(...)."""
    cur = {"eth0": st(), "wlan0": st(ip="192.168.4.120", bssid="aa:bb:cc:00:00:02")}
    monkeypatch.setattr(probe, "read_state", lambda iface: dict(cur[iface]))
    monkeypatch.setattr(probe, "check_link_speed", lambda iface: None)
    monkeypatch.setattr(probe, "check_ipv6", lambda iface, s: None)
    monkeypatch.setattr(probe, "wifi_detail", lambda iface: ("TestNet", "disconnected"))
    return cur


def test_router_change_alerts_dns_change_doesnt(pr, db, states, alerts):
    pr.check_state()
    states["eth0"] = st(gw="192.168.1.1", dns="192.168.1.1")
    pr.check_state()
    assert sorted(e["kind"] for e in events(db)) == ["dns_change", "gateway_change"]
    assert alerts.titles() == ["The network's router changed"]


def test_wifi_roam(pr, db, states):
    pr.check_state()
    states["wlan0"]["bssid"] = "aa:bb:cc:00:00:03"
    pr.check_state()
    [e] = events(db)
    assert (e["kind"], e["detail"]) == ("wifi_roam", "aa:bb:cc:00:00:02 -> aa:bb:cc:00:00:03")


def test_wifi_drop_short_and_long(pr, db, states, clock, alerts):
    pr.check_state()
    states["wlan0"] = st(ip=None, link="down")
    clock.sleep(10)
    pr.check_state()
    [e] = events(db)
    assert (e["kind"], e["iface"], e["ts_end"]) == ("link_down", "wlan0", 0)
    clock.sleep(5)                               # back after 5 s: logged, below alert limit
    states["wlan0"] = st(ip="192.168.4.120", bssid="aa:bb:cc:00:00:02")
    pr.check_state()
    assert events(db)[0]["ts_end"] == clock.t and alerts == []
    states["wlan0"] = st(ip=None, link="down")
    pr.check_state()
    for _ in range(31):                          # off for over 5 minutes: one "not connected"
        clock.sleep(10)
        pr.check_state()
    assert alerts.titles() == ["Wi-Fi not connected"]
    states["wlan0"] = st(ip="192.168.4.120", bssid="aa:bb:cc:00:00:02")
    pr.check_state()
    assert alerts.titles()[-1].startswith("Wi-Fi back after")


def test_wifi_joined_without_address_counts_as_down(pr, db, states, clock):
    pr.check_state()
    states["wlan0"] = st(ip=None)                # associated, no DHCP address
    pr.check_state()
    assert [e["kind"] for e in events(db)] == ["link_down"]


def test_wifi_drop_caused_by_own_reset_is_marked(pr, db, states, clock):
    pr.check_state()
    probe.meta_set(db, "wifi_reset_at", clock.t)
    states["wlan0"] = st(ip=None, link="down")
    pr.check_state()
    assert events(db)[0]["detail"].startswith(probe.RESET_DETAIL)


# ------------------------------------------------------------------ DHCP server check
def offer(server, ip="192.168.4.20"):
    return {"server": server, "server_mac": "aa:bb:cc:00:00:01", "offered_ip": ip,
            "router": server, "dns": server, "lease_s": 86400, "ms": 4.2}


@pytest.fixture
def dhcp_answers(pr, monkeypatch):
    answers = []
    monkeypatch.setattr(probe.dhcp, "discover", lambda iface: answers.pop(0) if answers else [])
    monkeypatch.setattr(probe, "iface_ipv4", lambda iface: ("192.168.4.20", 24))
    return answers


def test_dhcp_never_answers_notes_once_no_alert(pr, db, dhcp_answers, alerts):
    for _ in range(3):
        pr.check_dhcp()
    assert [e["kind"] for e in events(db)] == ["note"] and alerts == []


def test_dhcp_two_servers_alert_once_then_silence_alerts(pr, db, dhcp_answers, alerts):
    two = [offer("192.168.4.1"), offer("192.168.1.1", "192.168.1.50")]
    dhcp_answers += [two, two]
    pr.check_dhcp()
    pr.check_dhcp()
    assert [e["kind"] for e in events(db)] == ["dhcp_multi_server"]
    pr.check_dhcp()                              # nobody answers (2 tries), after answering before
    assert events(db)[-1]["kind"] == "dhcp_no_answer"
    assert alerts.titles() == ["Two devices are handing out addresses",
                               "Address server not answering"]


def test_dhcp_server_change(pr, db, dhcp_answers, alerts):
    dhcp_answers += [[offer("192.168.4.1")], [offer("192.168.4.254")]]
    pr.check_dhcp()
    pr.check_dhcp()
    assert [e["kind"] for e in events(db)] == ["dhcp_server_change"]
    assert alerts.titles() == ["Address server changed"]


# ------------------------------------------------------------------ LAN scan, DNS
def test_lan_scan_baseline_then_new_device_and_conflict(pr, db, fx, monkeypatch, alerts):
    monkeypatch.setattr(probe, "iface_ipv4", lambda iface: ("192.168.4.20", 24))
    out = {"text": fx("arp-scan.txt")}
    monkeypatch.setattr(probe, "run", lambda cmd, timeout=30: (0, out["text"], ""))
    pr.check_lan()
    assert [e["kind"] for e in events(db)] == ["ip_conflict"]   # .40 answered by two MACs
    assert db.execute("SELECT COUNT(*) FROM devices").fetchone()[0] == 5
    out["text"] = "192.168.4.77\taa:bb:cc:00:00:77\tNew Thing\n"
    pr.check_lan()
    assert events(db)[-1]["kind"] == "new_device"
    assert alerts.titles() == ["Two devices share one IP address"]


def test_dns_fail_after_three_checks(pr, db, fx, monkeypatch):
    pr.prev["eth0"] = st()
    pr.prev["wlan0"] = st(ip="192.168.4.120")
    monkeypatch.setattr(probe, "iface_ipv4", lambda iface: ("192.168.4.20", 24))
    monkeypatch.setattr(probe, "run", lambda cmd, timeout=30: (9, fx("dig-timeout.txt"), ""))
    for _ in range(4):
        pr.check_dns()
    assert [(e["kind"], e["iface"]) for e in events(db)] == [("dns_fail", "eth0"),
                                                            ("dns_fail", "wlan0")]
    assert db.execute("SELECT COUNT(*) FROM dns WHERE ms IS NULL").fetchone()[0] == 16


# ------------------------------------------------------------------ backhaul (satellite)
def test_backhaul_records_both_directions(pr, db, fx, monkeypatch):
    monkeypatch.setitem(probe.conf["general"], "peers", "cc-netmon-1")
    monkeypatch.setattr(probe, "iface_ipv4", lambda iface: ("192.168.4.21", 24))
    monkeypatch.setattr(probe, "peer_lan_ip", lambda peer: "192.168.4.20")
    monkeypatch.setattr(probe, "run", lambda cmd, timeout=30: (0, fx("iperf3.json"), ""))
    pr.check_backhaul()
    r = db.execute("SELECT peer, peer_ip, to_peer_mbps, from_peer_mbps, error FROM backhaul").fetchone()
    assert (r[0], r[1], round(r[2]), round(r[3]), r[4]) == ("cc-netmon-1", "192.168.4.20", 640, 640, None)


def test_backhaul_failure_logged(pr, db, fx, monkeypatch):
    monkeypatch.setitem(probe.conf["general"], "peers", "cc-netmon-1")
    monkeypatch.setattr(probe, "iface_ipv4", lambda iface: ("192.168.4.21", 24))
    monkeypatch.setattr(probe, "peer_lan_ip", lambda peer: "192.168.4.20")
    monkeypatch.setattr(probe, "run", lambda cmd, timeout=30: (1, fx("iperf3-refused.json"), ""))
    pr.check_backhaul()
    assert events(db)[0]["kind"] == "backhaul_fail"
    assert "Connection refused" in db.execute("SELECT error FROM backhaul").fetchone()[0]


def test_peer_lan_ip_cached_for_when_tailscale_is_down(pr, db, monkeypatch):
    monkeypatch.setattr(probe, "fetch_peer", lambda p, path: {"role": "gateway", "eth0_ip": "192.168.4.20"})
    assert pr.peer_lan_ip("cc-netmon-1") == "192.168.4.20"

    def offline(p, path):
        raise OSError("timed out")
    monkeypatch.setattr(probe, "fetch_peer", offline)
    assert pr.peer_lan_ip("cc-netmon-1") == "192.168.4.20"
    monkeypatch.setattr(probe, "fetch_peer", lambda p, path: {"role": "satellite", "eth0_ip": "x"})
    assert pr.peer_lan_ip("cc-netmon-1") is None  # only a gateway unit is a backhaul target
