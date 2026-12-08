"""The pinger's outage rules, stepped one second at a time with fake ping results
(no ping processes, no Pi). last_ok[(iface, role)] is "the last good reply", exactly
what the ping workers keep up to date."""
import pytest

import pinger

T0 = 1_800_000_000.0


class Sync:
    """threading stand-in: Thread(...).start() runs the target right away."""
    class Thread:
        def __init__(self, target, args=(), daemon=None):
            self.target, self.args = target, args

        def start(self):
            self.target(*self.args)


@pytest.fixture
def pg(db, alerts, monkeypatch):
    monkeypatch.setattr(pinger, "alerter", alerts)
    for state in (pinger.last_ok, pinger.v6_since, pinger.v4_bad, pinger.started,
                  pinger.link_ok, pinger.stuck, pinger.stuck_last, pinger.open_ev):
        state.clear()
    pinger.resetting.clear()
    pinger.buf.clear()
    resets = []
    monkeypatch.setattr(pinger, "threading", Sync)
    monkeypatch.setattr(pinger, "reset_wifi",
                        lambda iface, n, ev_id, detail: (resets.append(n), pinger.resetting.discard(iface)))
    monkeypatch.setattr(pinger, "wifi_link", lambda iface: ("aa:bb:cc:00:00:02", -48))
    pinger.started["eth0"] = T0
    pg = pinger
    pg.resets = resets
    return pg


def events(db, kind=None):
    rows = db.execute("SELECT kind, iface, ts_start, ts_end FROM events ORDER BY id")
    return [dict(r) for r in rows if kind is None or r["kind"] == kind]


def run(pg, db, start, end, ok):
    """Step from `start` to `end` (seconds after T0). ok(t) -> roles answering at t,
    e.g. {("eth0", "gateway"), ("eth0", "internet")}."""
    for s in range(start, end):
        t = T0 + s
        for key in ok(t - T0):
            pg.last_ok[key] = t
        pg.outage_tick(db, t)


GW, INET, INET6 = ("eth0", "gateway"), ("eth0", "internet"), ("eth0", "internet6")


def test_internet_outage_opens_closes_and_alerts(pg, db, alerts):
    run(pg, db, 0, 120, lambda s: {GW, INET} if not 60 <= s < 80 else {GW})
    [e] = events(db)
    assert e["kind"] == "internet_down"
    assert e["ts_start"] == T0 + 60 and e["ts_end"] == T0 + 80  # from the first missed reply
    assert alerts.titles() == ["Internet outage, 20s"]
    assert alerts[0]["priority"] == "high"


def test_short_outage_logged_not_alerted(pg, db, alerts):
    run(pg, db, 0, 60, lambda s: {GW, INET} if not 30 <= s < 36 else {GW})
    assert [e["kind"] for e in events(db)] == ["internet_down"] and alerts == []


def test_two_seconds_without_reply_is_not_an_outage(pg, db):
    run(pg, db, 0, 60, lambda s: {GW, INET} if s not in (30, 31) else {GW})
    assert events(db) == []


def test_router_down_is_not_also_an_internet_outage(pg, db, alerts):
    run(pg, db, 0, 120, lambda s: {GW, INET} if not 50 <= s < 90 else set())
    assert [e["kind"] for e in events(db)] == ["gateway_down"]
    assert alerts.titles() == ["Lost the main router, 40s"]


def test_grace_period_after_start(pg, db):
    run(pg, db, 0, 14, lambda s: set())          # nothing yet in the first 15 s: no outage
    assert events(db) == []


# ------------------------------------------------------------------ IPv6
def test_ipv6_only_outage(pg, db, alerts):
    pg.v6_since["eth0"] = T0
    run(pg, db, 0, 120, lambda s: {GW, INET} | ({INET6} if not 40 <= s < 70 else set()))
    [e] = events(db)
    assert (e["kind"], e["ts_start"], e["ts_end"]) == ("ipv6_down", T0 + 40, T0 + 70)
    assert alerts.titles() == ["Internet over IPv6 down, 30s"]
    assert alerts[0]["priority"] == "default"   # IPv4 still worked: not urgent


def test_whole_internet_outage_not_logged_twice_as_ipv6(pg, db):
    pg.v6_since["eth0"] = T0
    # IPv4 and IPv6 both down 40-70; IPv6 comes back 2 s after IPv4
    run(pg, db, 0, 120, lambda s: {GW} | ({INET} if not 40 <= s < 70 else set())
                                       | ({INET6} if not 40 <= s < 72 else set()))
    assert [e["kind"] for e in events(db)] == ["internet_down"]


def test_ipv6_ignored_without_ipv6(pg, db):
    run(pg, db, 0, 120, lambda s: {GW, INET})   # never any IPv6 reply, but no IPv6 either
    assert events(db) == []


# ------------------------------------------------------------------ Wi-Fi
WGW, WINET = ("wlan0", "gateway"), ("wlan0", "internet")


def test_wifi_not_connected_is_not_a_router_outage(pg, db):
    pg.started["wlan0"] = T0
    pg.link_ok["wlan0"] = False
    run(pg, db, 0, 120, lambda s: {GW, INET})
    assert events(db) == []


def test_record_drops_wifi_pings_while_not_connected(pg):
    pg.link_ok["wlan0"] = False
    pg.record(T0, "wlan0", "gateway", 3.0, "gateway")
    pg.link_ok["wlan0"] = True
    pg.record(T0 + 1, "wlan0", "gateway", 3.0, "gateway")
    assert pg.buf == [(T0 + 1, "wlan0", "gateway", 3.0)] and pg.last_ok[WGW] == T0 + 1


def test_flush_writes_batch(pg, db):
    pg.record(T0, "eth0", "1.1.1.1", 12.0, "internet")
    pg.record(T0 + 1, "eth0", "1.1.1.1", None, "internet")
    pg.flush(db)
    assert db.execute("SELECT COUNT(*) FROM pings").fetchone()[0] == 2 and pg.buf == []


def test_stuck_wifi_reset_backoff_and_recovery(pg, db, alerts):
    pg.started["wlan0"] = T0
    pg.link_ok["wlan0"] = True
    # Wi-Fi stops passing traffic at 20 s while the cable reaches the router fine
    wifi_ok = lambda s: s < 20 or s >= 1000
    run(pg, db, 0, 1100, lambda s: {GW, INET} | ({WGW, WINET} if wifi_ok(s) else set()))
    stuck = events(db, "wifi_stuck")
    assert len(stuck) == 1 and stuck[0]["ts_start"] == T0 + 20
    assert stuck[0]["ts_end"] == T0 + 1000
    assert alerts.titles()[0] == "Monitor's Wi-Fi stuck, resetting it"
    # resets right away, then after 2 and 5 more minutes (the 4th would be at 15 min)
    assert pg.resets == [1, 2, 3]
    assert len(events(db, "wifi_recovered")) == 1
    # the Wi-Fi "router down" during it is logged but not alerted: the stuck alert covers it
    assert len(events(db, "gateway_down")) == 1
    assert not any(t.startswith("Lost the main router") for t in alerts.titles())


def test_wifi_not_stuck_when_cable_is_down_too(pg, db):
    pg.started["wlan0"] = T0
    pg.link_ok["wlan0"] = True
    run(pg, db, 0, 400, lambda s: {GW, INET, WGW, WINET} if s < 20 else set())
    assert events(db, "wifi_stuck") == []        # the whole network is down, not our Wi-Fi


def test_outage_alert_wording_by_role(monkeypatch):
    title, body = pinger.outage_alert("gateway_down", "eth0", T0, T0 + 60)
    assert "rebooted" in body
    monkeypatch.setattr(pinger, "UNIT_ROLE", "satellite")
    title, body = pinger.outage_alert("gateway_down", "eth0", T0, T0 + 60)
    assert "backhaul" in body
    title, body = pinger.outage_alert("gateway_down", "wlan0", T0, T0 + 60)
    assert "Wi-Fi coverage" in body
