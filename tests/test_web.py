"""Dashboard, setup page, API and export, through Flask's test client (no server, no Pi).
The setup page's calls to ccmon-wifi / ccmon-reset are captured, not run."""
import io
import json
import subprocess
import zipfile

import pytest

import web

T0 = 1_800_000_000.0


class Ran:
    """Stands in for subprocess.run: records each call, returns a canned result."""
    def __init__(self, rc=0, out="Joined 'TestNet'."):
        self.calls, self.rc, self.out = [], rc, out

    def __call__(self, cmd, input=None, **kw):
        self.calls.append({"cmd": cmd, "input": input})
        return subprocess.CompletedProcess(cmd, self.rc, self.out, "")


@pytest.fixture
def client(db, monkeypatch):
    monkeypatch.setattr(web, "wifi_status", lambda conf: {})
    monkeypatch.setattr(web, "active_interfaces", lambda conf: ["eth0"])
    web.app.config["TESTING"] = True
    return web.app.test_client()


@pytest.fixture
def ran(monkeypatch):
    r = Ran()
    monkeypatch.setattr(web.subprocess, "run", r)
    return r


# ------------------------------------------------------------------ setup page
def test_wifi_password_goes_on_stdin_never_argv(client, ran):
    pw = "s3cret pass!"
    resp = client.post("/setup", data={"action": "wifi", "ssid": "TestNet", "password": pw})
    assert resp.status_code == 200 and b"Joined" in resp.data
    [c] = ran.calls
    assert c["cmd"] == ["sudo", "/usr/local/bin/ccmon-wifi", "--stdin", "--", "TestNet"]
    assert c["input"] == pw and not any(pw in a for a in c["cmd"])


def test_wifi_ssid_starting_with_dash_is_not_an_option(client, ran):
    client.post("/setup", data={"action": "wifi", "ssid": "--remove", "password": "x" * 8,
                                "hidden": "on"})
    assert ran.calls[0]["cmd"][-3:] == ["--hidden", "--", "--remove"]


def test_wifi_failure_is_shown(client, monkeypatch):
    monkeypatch.setattr(web.subprocess, "run", Ran(rc=1, out="Not connected: the password for 'TestNet' was not accepted."))
    resp = client.post("/setup", data={"action": "wifi", "ssid": "TestNet", "password": "wrongpass"})
    assert b"was not accepted" in resp.data


def test_wifi_timeout_removes_the_half_made_profile(client, monkeypatch):
    calls = []

    def slow(cmd, input=None, **kw):
        calls.append(cmd)
        if "--stdin" in cmd:
            raise subprocess.TimeoutExpired(cmd, 120)
        return subprocess.CompletedProcess(cmd, 0, "", "")
    monkeypatch.setattr(web.subprocess, "run", slow)
    resp = client.post("/setup", data={"action": "wifi", "ssid": "TestNet", "password": "12345678"})
    assert calls[-1] == ["sudo", "/usr/local/bin/ccmon-wifi", "--remove"]
    assert b"more than 2 minutes" in resp.data


def test_new_test_passes_job_details_to_ccmon_reset(client, ran):
    client.post("/setup", data={"action": "reset", "customer": "Jane Smith", "job": "1042",
                                "site": "Office", "role": "satellite", "peers": "cc-netmon-1"})
    assert ran.calls[0]["cmd"] == [
        "sudo", "/usr/local/bin/ccmon-reset", "--yes", "--customer", "Jane Smith", "--job",
        "1042", "--site", "Office", "--role", "satellite", "--peers", "cc-netmon-1"]


def test_setup_only_ever_calls_the_two_allowed_tools(client, ran):
    for action in ("wifi", "reset", "nowifi", "bogus"):
        client.post("/setup", data={"action": action, "ssid": "x", "password": "12345678"})
    used = {c["cmd"][1] for c in ran.calls}
    assert used <= {"/usr/local/bin/ccmon-wifi", "/usr/local/bin/ccmon-reset"}
    assert all(c["cmd"][0] == "sudo" for c in ran.calls)


# ------------------------------------------------------------------ pages and API
PAGES = ["/", "/report", "/setup", "/api/info", "/api/status", "/api/network",
         "/api/series?hours=0", "/api/tests?since=0", "/api/outages?since=0",
         "/api/events", "/api/report"]


@pytest.mark.parametrize("path", PAGES)
def test_pages_work_on_an_empty_database(client, path):
    assert client.get(path).status_code == 200


def seed(db):
    from common import meta_set
    meta_set(db, "test_start", T0)
    db.executemany("INSERT INTO pings VALUES(?,?,?,?)",
                   [(T0 + s, "eth0", t, None if 600 <= s < 700 and t != "gateway" else 5.0)
                    for s in range(0, 3600, 5) for t in ("gateway", "1.1.1.1")])
    db.executemany("INSERT INTO events(ts_start,ts_end,kind,iface,detail) VALUES(?,?,?,?,?)",
                   [(T0 + 600, T0 + 700, "internet_down", "eth0", ""),
                    (T0 + 900, T0 + 900, "dns_change", "eth0", "a -> b"),
                    (T0 + 1200, 0, "link_down", "eth0", "link went down")])   # still open
    db.execute("INSERT INTO speedtests(ts,iface,down_mbps,up_mbps,ping_ms,ts_start) "
               "VALUES(?,?,?,?,?,?)", (T0 + 2000, "eth0", 700, 40, 14, T0 + 1940))
    db.commit()


@pytest.mark.parametrize("path", PAGES)
def test_pages_work_with_data(client, db, path, monkeypatch):
    monkeypatch.setenv("CCMON_NOW", str(T0 + 3600))
    seed(db)
    assert client.get(path).status_code == 200


def test_report_counts_and_open_event(client, db, monkeypatch):
    monkeypatch.setenv("CCMON_NOW", str(T0 + 3600))
    seed(db)
    r = json.loads(client.get("/api/report").data)
    eth = r["per_iface"]["eth0"]
    assert eth["count"] == 1                               # link drops are listed, not counted
    assert [e["kind"] for e in eth["outages"]] == ["internet_down", "link_down"]
    assert eth["outages"][1]["end"] == T0 + 3600           # still open: runs to "now"
    assert eth["down"] == 100
    assert any("internet connection dropped 1 time" in t for _, t in r["findings"])
    out = json.loads(client.get(f"/api/outages?since={T0}").data)
    assert [e["kind"] for e in out] == ["internet_down", "link_down"]


def test_export_has_every_table_and_no_config(client, db, monkeypatch):
    monkeypatch.setenv("CCMON_NOW", str(T0 + 3600))
    seed(db)
    resp = client.get("/export.zip")
    z = zipfile.ZipFile(io.BytesIO(resp.data))
    assert sorted(z.namelist()) == sorted(f"{t}.csv" for t in (
        "events", "pings", "speedtests", "dns", "wifi", "devices", "backhaul", "dhcp",
        "leases", "arp", "meta"))
    blob = b"".join(z.read(n) for n in z.namelist()).lower()
    for secret in (b"psk", b"password", b"ntfy_topic", b"tskey"):
        assert secret not in blob


# ------------------------------------------------------------------ report logic
def ev(kind, a, b, iface="eth0", id=None):
    return {"id": id, "kind": kind, "iface": iface, "ts_start": a, "end": b, "dur": b - a}


def test_outage_inside_own_speed_test_is_not_counted():
    tests = web.Windows([(T0, T0 + 70, "speed test")])
    inside, outlasts = ev("internet_down", T0 + 10, T0 + 20), ev("internet_down", T0 + 10, T0 + 200)
    web.tag_events([inside, outlasts], tests, {})
    assert inside["during"] == "speed test" and outlasts["during"] is None
    assert web.counted([inside, outlasts]) == [outlasts]


def test_wifi_problems_while_monitor_wifi_stuck_are_not_counted():
    stuck = {"wlan0": [(T0, T0 + 600)]}
    evs = [ev("gateway_down", T0 + 3, T0 + 300, "wlan0"), ev("wifi_ipv6_lost", T0 + 50, T0 + 90, "wlan0"),
           ev("gateway_down", T0 + 3, T0 + 300, "eth0")]
    web.tag_events(evs, web.Windows([]), stuck)
    assert [bool(e["during"]) for e in evs] == [True, True, False]


@pytest.mark.parametrize("mine,theirs,role,want", [
    # Logger A = gateway unit, Logger B = satellite unit (runbook Track B)
    ([("internet_down", 0, 60)], [("internet_down", 1, 61)], "gateway", "isp"),
    ([("gateway_down", 0, 60)], [("gateway_down", 0, 60)], "gateway", "router"),
    ([], [("gateway_down", 0, 30)], "gateway", "backhaul"),
    ([("internet_down", 0, 60)], [], "gateway", "gw_only"),
    ([("internet_down", 0, 60)], [], "satellite", "sat_only"),
    ([("gateway_down", 0, 30)], [], "satellite", "backhaul"),
])
def test_combined_view_verdicts(monkeypatch, mine, theirs, role, want):
    conf = web.load_conf()
    conf["general"]["peers"] = "cc-netmon-2"
    peer_events = [dict(ev(k, T0 + a, T0 + b, id=100 + i), ts_end=T0 + b)
                   for i, (k, a, b) in enumerate(theirs)]

    def fetch(peer, path, timeout=6):
        if path == "/api/info":
            return {"role": "satellite" if role == "gateway" else "gateway", "now": T0,
                    "eth0_speed": 1000, "eth0_duplex": "full"}
        return [dict(e) for e in peer_events]
    monkeypatch.setattr(web, "fetch_peer", fetch)
    monkeypatch.setenv("CCMON_NOW", str(T0))
    mine_ev = [ev(k, T0 + a, T0 + b, id=i) for i, (k, a, b) in enumerate(mine)]
    for e in mine_ev:
        e["during"] = None
    c = web.combine(conf, role, mine_ev, T0)
    assert [i["verdict"] for i in c["incidents"]] == [want]


def test_combined_view_reports_unreachable_peer(monkeypatch):
    conf = web.load_conf()
    conf["general"]["peers"] = "cc-netmon-1"

    def down(peer, path, timeout=6):
        raise OSError("timed out")
    monkeypatch.setattr(web, "fetch_peer", down)
    c = web.combine(conf, "satellite", [], T0)
    assert c["error"].startswith("Couldn't reach the other unit (cc-netmon-1)")


def test_combined_view_both_units_same_role(monkeypatch):
    conf = web.load_conf()
    conf["general"]["peers"] = "cc-netmon-2"
    monkeypatch.setattr(web, "fetch_peer", lambda p, path, timeout=6: {"role": "gateway"}
                        if path == "/api/info" else [])
    assert "Both units are set to the 'gateway' role" in web.combine(conf, "gateway", [], T0)["error"]
