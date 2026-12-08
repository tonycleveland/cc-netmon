#!/usr/bin/env python3
"""Run the dashboard/report against simulated data, no Pi needed.

Seeds two linked units (gateway on :8101, satellite on :8102) with a day of
pings and a known set of outages, starts both web servers, and optionally
screenshots every page.

    pip install flask waitress            # once
    python tools/simulate.py              # servers stay up until Ctrl+C
    python tools/simulate.py --shots out  # also save PNGs (needs: pip install playwright
                                          #   && playwright install chromium)
    python tools/simulate.py --check      # render every page once, exit non-zero on error

Expected result of the seeded scenario (the regression test for diagnosis logic):
    1x internet line   - both units lose the internet, router stays up
    2x backhaul        - only the satellite loses the router
    1x main router     - both units lose the router (a reboot: ARP silent too)
plus, on the gateway unit, one DHCP check that found two address servers, a 10 Mb/s
cable (speed and backhaul marked "limited by monitor's link"), a short internet drop
inside its own speed test (listed, not counted), 40 min of stuck Wi-Fi (left out) and
IPv6 in use with one 5-minute IPv6-only outage and one address-range change. The
satellite unit's network shows as not using IPv6. The gateway unit's Wi-Fi
loses its IPv6 once while the cable keeps it.
"""
import argparse
import importlib
import json
import os
import random
import shutil
import subprocess
import sys
import time
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP = os.path.join(ROOT, "ccmon")
SIM = os.path.join(ROOT, ".sim")
sys.path.insert(0, APP)


def seed(name, role, peer_port, port, events, backhaul=False, wifi=False):
    d = os.path.join(SIM, name)
    os.makedirs(d)
    conf = open(os.path.join(ROOT, "etc", "ccmon.conf")).read()
    conf = (conf.replace("role = gateway", f"role = {role}")
                .replace("peers =", f"peers = 127.0.0.1:{peer_port}")
                .replace("port = 80", f"port = {port}")
                .replace("customer = Unassigned", "customer = Jane Smith")
                .replace("job_id =", "job_id = 1042")
                .replace("site =", "site = " + ("office, at gateway eero" if role == "gateway"
                                                 else "upstairs satellite eero")))
    open(os.path.join(d, "ccmon.conf"), "w").write(conf)
    os.environ["CCMON_DATA"], os.environ["CCMON_CONF"] = d, os.path.join(d, "ccmon.conf")
    import common
    importlib.reload(common)
    con = common.connect()
    now = time.time()
    start = now - 86400
    common.meta_set(con, "test_start", start)
    # the gateway unit's cable came up at 10 Mb/s (as in the 2026-12-04 home test)
    common.meta_set(con, "link_speed:eth0", "10/full" if role == "gateway" else "1000/full")
    base = 2 if role == "gateway" else 9
    ifaces = ["eth0"] + (["wlan0"] if wifi else [])
    rows = [(t, i, tg, None if random.random() < .002 else b * (3 if i == "wlan0" else 1)
             + random.expovariate(.4))
            for t in range(int(start), int(now), 10) for i in ifaces
            for tg, b in (("gateway", base), ("1.1.1.1", 15), ("8.8.8.8", 17))]
    con.executemany("INSERT INTO pings VALUES(?,?,?,?)", rows)
    # IPv6: in use at the gateway unit (one IPv6-only outage), not on the satellite's network
    v6 = [(start + a, start + b) for a, b, k, i in events if k == "ipv6_down"]
    common.meta_set(con, "ipv6:eth0", "2601:47:4000:ab::/64" if role == "gateway" else "")
    if wifi:  # the Wi-Fi has it too, but lost it once (see wifi_ipv6_lost below)
        common.meta_set(con, "ipv6:wlan0", "2601:47:4000:ab::/64")
    if role == "gateway":
        con.executemany("INSERT INTO pings VALUES(?,?,?,?)",
                        [(t, "eth0", "2606:4700:4700::1111",
                          None if any(a <= t <= b for a, b in v6) else 14 + random.expovariate(.4))
                         for t in range(int(start), int(now), 10)])
    con.executemany("INSERT INTO events(ts_start,ts_end,kind,iface,detail) VALUES(?,?,?,?,'')",
                    [(start + a, start + b, k, i) for a, b, k, i in events])
    for k in range(12):
        ts = start + k * 7200 + 900
        if role == "gateway":
            con.execute("INSERT INTO speedtests VALUES(?,?,?,?,?,?,?,?,?)",
                        (ts, "eth0", random.uniform(280, 330), random.uniform(20, 24), 12, 2, "Sim",
                         None, ts - 40))
            con.execute("INSERT INTO dns VALUES(?,?,?,?,?)", (ts, "eth0", "google.com", "192.168.4.1",
                                                              random.choice([8, 12, 15])))
        if wifi:
            con.execute("INSERT INTO wifi VALUES(?,?,?,?,?,?)",
                        (ts, "Smith", "aa:bb:cc:00:00:0" + str(k % 2), -60 - random.random() * 10, 5180, 400))
    # address checks: 15-min DHCP checks (gateway), lease renewals every 12 h, ARP every 60 s.
    # The router outage (T3) is a reboot, so ARP goes silent during it.
    if role == "gateway":
        for k in range(96):
            ts = start + k * 900 + 30
            offers = [("192.168.4.1", "aa:bb:cc:00:00:01", "192.168.4.20", "192.168.4.1")]
            if k == 40:  # the ISP router briefly hands out addresses too
                offers.append(("192.168.1.1", "dd:ee:ff:00:00:01", "192.168.1.50", "192.168.1.1"))
            for srv, mac, ip, gw in offers:
                con.execute("INSERT INTO dhcp VALUES(?,?,?,?,?,?,?,?,?,?)",
                            (ts, "eth0", srv, mac, ip, gw, gw, 86400, random.uniform(3, 40), None))
        con.execute("INSERT INTO events(ts_start,ts_end,kind,iface,detail) VALUES(?,?,?,?,?)",
                    (start + 40 * 900 + 30, start + 40 * 900 + 30, "dhcp_multi_server", "eth0",
                     "192.168.4.1 (aa:bb:cc:00:00:01) offered 192.168.4.20, router 192.168.4.1; "
                     "192.168.1.1 (dd:ee:ff:00:00:01) offered 192.168.1.50, router 192.168.1.1"))
    if role == "gateway":
        con.executemany("INSERT INTO devices VALUES(?,?,?,?,?)",
                        [(m, ip, v, start, now) for m, ip, v in (
                            ("aa:bb:cc:00:00:01", "192.168.4.1", "eero inc."),
                            ("dd:ee:ff:00:00:01", "192.168.1.1", "ARRIS Group, Inc."),
                            ("10:20:30:40:50:60", "192.168.4.31", "Apple, Inc."),
                            ("10:20:30:40:50:61", "192.168.4.32", "Dell Inc."))])
    for k in range(3):
        con.execute("INSERT INTO leases VALUES(?,?,?,?,?,?)",
                    (start + 60 + k * 41000, "eth0", "192.168.4.1", "192.168.4.20", 86400,
                     start + 60 + k * 41000 + 86400))
    down = [(start + a, start + b) for a, b, k, i in events if k == "gateway_down"]
    con.executemany("INSERT INTO arp VALUES(?,?,?,?,?)",
                    [(t, "eth0", "192.168.4.1",
                      None if any(a <= t <= b for a, b in down) else random.uniform(0.4, 2),
                      "" if any(a <= t <= b for a, b in down) else "aa:bb:cc:00:00:01")
                     for t in range(int(start), int(now), 60)])
    if backhaul:
        for k in range(20):
            con.execute("INSERT INTO backhaul VALUES(?,?,?,?,?,?,?,?)",
                        (start + k * 3600, "cc-netmon-1", "192.168.4.20",
                         random.uniform(30, 420), random.uniform(30, 450), 3, None,
                         start + k * 3600 - 20))
    con.commit()
    return d


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--shots", help="folder for page screenshots")
    ap.add_argument("--check", action="store_true", help="render all pages once and exit")
    args = ap.parse_args()
    for name in ("gateway", "satellite"):  # only our own folders: .sim/ also holds real exports
        shutil.rmtree(os.path.join(SIM, name), ignore_errors=True)
    T1, T2, T3 = 10000, 40000, 70000
    TS = 5 * 7200 + 900 - 20  # inside the gateway unit's 6th speed test (ends at +900)
    TW = 50000                # the gateway unit's own Wi-Fi gets stuck for 40 min
    TV = 60000                # IPv6-only outage at the gateway unit, IPv4 fine
    gw = seed("gateway", "gateway", 8102, 8101,
              [(T1, T1 + 95, "internet_down", "eth0"), (T3, T3 + 180, "gateway_down", "eth0"),
               (TS, TS + 12, "internet_down", "eth0"),         # during its own speed test
               (TW + 3, TW + 1200, "gateway_down", "wlan0"),   # caused by the stuck Wi-Fi
               (TW, TW + 2400, "wifi_stuck", "wlan0"), (TW + 125, TW + 125, "wifi_reset", "wlan0"),
               (TW + 1260, TW + 1260, "wifi_reset", "wlan0"),
               (TV, TV + 300, "ipv6_down", "eth0"),
               (TV + 4000, TV + 4000, "ipv6_prefix_change", "eth0"),
               (TV + 6000, TV + 6120, "wifi_ipv6_lost", "wlan0")],   # Wi-Fi only: mesh
              wifi=True)
    sat = seed("satellite", "satellite", 8101, 8102,
               [(T1 + 1, T1 + 97, "internet_down", "eth0"), (T2, T2 + 42, "gateway_down", "eth0"),
                (T2 + 5000, T2 + 5020, "gateway_down", "eth0"), (T3, T3 + 181, "gateway_down", "eth0")],
               backhaul=True)
    procs = []
    for d, unit, ip in ((gw, "cc-netmon-1", "192.168.4.20"), (sat, "cc-netmon-2", "192.168.4.21")):
        # CCMON_SIM: show only simulated values (unit name, addresses), never this PC's own
        env = dict(os.environ, CCMON_DATA=d, CCMON_CONF=os.path.join(d, "ccmon.conf"), CCMON_SIM="1",
                   CCMON_UNIT=unit, CCMON_SIM_IP=ip)
        procs.append(subprocess.Popen([sys.executable, "web.py"], cwd=APP, env=env))
    time.sleep(2.5)
    pages = ["/", "/report", "/setup", "/api/info", "/api/status", "/api/network", "/api/series?hours=0",
             "/api/outages?since=0", "/api/report", "/export.zip"]
    ok = True
    try:
        for port in (8101, 8102):
            for p in pages:
                try:
                    code = urllib.request.urlopen(f"http://127.0.0.1:{port}{p}", timeout=20).status
                except Exception as e:
                    code = e
                print(f":{port}{p} -> {code}")
                ok &= code == 200
        for port, want in ((8101, 10), (8102, 1000)):
            net = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{port}/api/network").read())
            got = next((i["link_speed"] for i in net["ifaces"] if i["iface"] == "eth0"), None)
            print(f":{port} eth0 link speed {got} Mb/s (expected {want}): {got == want}")
            ok &= got == want
        rep = urllib.request.urlopen("http://127.0.0.1:8102/report").read().decode()
        for want in ("Internet line (ISP / modem / ONT)", "Satellite lost its link", "Main router rebooted"):
            found = want in rep
            print(f"combined view has '{want}': {found}")
            ok &= found
        rep = urllib.request.urlopen("http://127.0.0.1:8101/report").read().decode()
        for want in ("handing out network addresses (DHCP): 192.168.1.1 and 192.168.4.1",
                     "didn&#39;t answer basic network checks (ARP) either", "2 servers",
                     "cable connected at only 10 Mbps", "limited by monitor's link",
                     "Not counted: during our monitor&#39;s own speed test",
                     "own Wi-Fi stopped passing traffic 1 time(s), 40m 0s in total",
                     "We reset it 2 time(s)",
                     "stopped working over IPv6 while the older connection type (IPv4) kept "
                     "working (total 5m 0s", "changed the home&#39;s IPv6 address range 1 time(s)",
                     "Wi-Fi lost its IPv6 addresses 1 time(s) (total 2m 0s)", "Wi-Fi: lost it 1×"):
            found = want in rep
            print(f"gateway report has '{want}': {found}")
            ok &= found
        g = json.loads(urllib.request.urlopen("http://127.0.0.1:8101/api/report").read())
        checks = [
            ("gateway unit: outage inside its speed test not counted",
             g["per_iface"]["eth0"]["count"] == 2),
            ("gateway unit: Wi-Fi outage while stuck not counted", g["per_iface"]["wlan0"]["count"] == 0),
            ("gateway unit: pings inside test windows left out",
             all(t["skipped"] > 0 for t in g["per_iface"]["eth0"]["targets"])),
        ]
        s = json.loads(urllib.request.urlopen("http://127.0.0.1:8102/api/report").read())
        checks.append(("satellite: backhaul marked limited (router unit's cable is 10 Mb/s)",
                       bool(s["backhaul"] and s["backhaul"]["limited"])))
        checks.append(("gateway unit: IPv6 in use, outage not counted against the cable",
                       bool(g["ipv6"] and g["ipv6"]["in_use"] and g["ipv6"]["down"] == 1)))
        net = json.loads(urllib.request.urlopen("http://127.0.0.1:8101/api/network").read())
        checks.append(("gateway unit: dashboard shows the Wi-Fi's IPv6 range",
                       any(i["iface"] == "wlan0" and i["ipv6"] for i in net["ifaces"])))
        checks.append(("satellite: IPv6 shown as not in use, no IPv6 findings",
                       bool(s["ipv6"] and not s["ipv6"]["in_use"]
                            and not any("IPv6" in t for _, t in s["findings"]))))
        for desc, passed in checks:
            print(f"{desc}: {passed}")
            ok &= passed
        if args.shots:
            from playwright.sync_api import sync_playwright
            os.makedirs(args.shots, exist_ok=True)
            with sync_playwright() as pw:
                b = pw.chromium.launch()
                desktop = b.new_page(viewport={"width": 1200, "height": 900})
                phone = b.new_page(viewport={"width": 390, "height": 844}, device_scale_factor=2,
                                   is_mobile=True, has_touch=True)
                for pg, suffix in ((desktop, ""), (phone, "-phone")):
                    for port, unit in ((8101, "gateway"), (8102, "satellite")):
                        for p, n in (("/", "dashboard"), ("/report", "report"), ("/setup", "setup")):
                            pg.goto(f"http://127.0.0.1:{port}{p}")
                            pg.wait_for_timeout(1500)
                            pg.screenshot(path=os.path.join(args.shots, f"{unit}-{n}{suffix}.png"),
                                          full_page=True)
                b.close()
            print(f"screenshots in {args.shots}")
        if args.check:
            sys.exit(0 if ok else 1)
        print("\nGateway:   http://127.0.0.1:8101/   Satellite: http://127.0.0.1:8102/   Ctrl+C to stop")
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        pass
    finally:
        for p in procs:
            p.terminate()


if __name__ == "__main__":
    main()
