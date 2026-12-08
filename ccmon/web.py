"""Dashboard, customer report, setup page and raw export (Flask, served by waitress)."""
import csv
import io
import os
import re
import statistics
import subprocess
import time
import zipfile

from flask import Flask, Response, jsonify, redirect, render_template, request

from common import now as clock
from common import (EVENT_LABELS, ROLES, SIMULATED, Windows, active_interfaces, app_version, arp_state,
                    connect, csv_list, dumps, fetch_peer, fmt_dur, fmt_ts, iface_gateway,
                    iface_ipv4, iface_ipv6, iface_link_speed, iface_ready, is_v6, jitter,
                    link_is_slow, load_conf,
                    merge_windows, meta_get, role, run, test_windows, unit_name,
                    wifi_stuck_periods)

BASE = os.path.dirname(os.path.abspath(__file__))
app = Flask(__name__, template_folder=os.path.join(BASE, "templates"),
            static_folder=os.path.join(BASE, "static"))
app.jinja_env.globals.update(fmt_ts=fmt_ts, fmt_dur=fmt_dur, labels=EVENT_LABELS, roles=ROLES,
                             unit=unit_name)


@app.context_processor
def inject_role():
    return {"role": role(load_conf()), "version": app_version()}
OUTAGE_KINDS = ("internet_down", "gateway_down", "link_down")
# IPv6-only outage: listed in the outage log and its own finding, but not counted as the
# connection being down (IPv4 kept working) and not part of the combined view.
V6_KINDS = ("ipv6_down",)


def db():
    return connect()


def window(con):
    start = float(meta_get(con, "test_start", 0) or 0)
    if not start:
        row = con.execute("SELECT MIN(ts) FROM pings").fetchone()
        start = row[0] or clock()
    return start, clock()


def link_speed(con, iface):
    """Wired link speed and duplex: live from the kernel, else the last the probe recorded."""
    if iface.startswith("wl"):
        return None, None
    speed, duplex = iface_link_speed(iface)
    if speed:
        return speed, duplex
    saved = meta_get(con, f"link_speed:{iface}", "")
    if "/" in saved:
        s, d = saved.split("/", 1)
        return int(s), d
    return None, None


def ev_end(e, now):
    return e["ts_end"] if e["ts_end"] not in (None, 0) else now


_peer_tests = {}  # peer -> (fetched at, windows): the dashboard asks every minute


def peer_test_windows(conf, since):
    """The linked unit's own speed/backhaul test windows: they load this unit's path too
    (the satellite's backhaul test runs across the gateway unit's link, and the gateway's
    speed test fills the internet line both units use). None if it can't be reached."""
    peers = csv_list(conf["general"]["peers"])
    if not peers:
        return []
    peer = peers[0]
    hit = _peer_tests.get(peer)
    if hit and time.time() - hit[0] < 300 and hit[2] <= since:
        return [w for w in hit[1] if w[1] >= since]
    try:
        wins = [(w["start"], w["end"], w["kind"])
                for w in fetch_peer(peer, f"/api/tests?since={since}", timeout=4)]
    except Exception:
        return hit[1] if hit else None
    _peer_tests[peer] = (time.time(), wins, since)
    return wins


def all_test_windows(con, conf, since):
    """(this unit's and the linked unit's test windows, merged; peer reachable?)"""
    own = test_windows(con, since)
    peer = peer_test_windows(conf, since)
    return merge_windows(own + (peer or [])), peer is not None


# ------------------------------------------------------------------ API
@app.route("/api/status")
def api_status():
    con, now = db(), clock()
    out = {}
    for (iface,) in con.execute("SELECT DISTINCT iface FROM pings WHERE ts>?", (now - 120,)):
        row = {}
        for target, in con.execute("SELECT DISTINCT target FROM pings WHERE iface=? AND ts>?",
                                   (iface, now - 120)):
            r = con.execute("SELECT rtt_ms FROM pings WHERE iface=? AND target=? AND ts>? "
                            "ORDER BY ts DESC LIMIT 10", (iface, target, now - 30)).fetchall()
            ok = [x[0] for x in r if x[0] is not None]
            row[target] = {"up": bool(ok), "rtt": ok[0] if ok else None}
        out[iface] = row
    open_ev = [dict(e) for e in con.execute(
        "SELECT * FROM events WHERE (ts_end IS NULL OR ts_end=0) AND kind IN (?,?,?)", OUTAGE_KINDS)]
    return jsonify(status=out, open_events=open_ev, now=now, wifi=wifi_status(load_conf()))


def wifi_status(conf, iface="wlan0"):
    """Saved Wi-Fi profile and whether it's actually connected (associated + address)."""
    _, ssid, _ = run(["nmcli", "-g", "802-11-wireless.ssid", "connection", "show",
                      conf["general"]["wifi_connection"]])
    if not ssid.strip():
        return {"saved": False, "iface": iface}
    _, state, _ = run(["nmcli", "-g", "GENERAL.STATE", "device", "show", iface])
    return {"saved": True, "iface": iface, "ssid": ssid.strip(), "connected": iface_ready(iface),
            "state": state.strip(), "ip": iface_ipv4(iface)[0]}


@app.route("/api/network")
def api_network():
    """Router, DHCP, DNS, lease and Wi-Fi details for the dashboard's Network panel.
    Live values come from `ip`/`nmcli`; the rest from what the probes recorded."""
    con, conf, now = db(), load_conf(), clock()
    start = window(con)[0]
    ifaces = list(dict.fromkeys(active_interfaces(conf) + [r[0] for r in con.execute(
        "SELECT DISTINCT iface FROM pings WHERE ts>?", (now - 300,))]))
    vendor = lambda mac: (con.execute("SELECT vendor FROM devices WHERE mac=?", (mac,)).fetchone()
                          or [""])[0] if mac else ""
    out = []
    for iface in ifaces:
        ip, prefix = iface_ipv4(iface)
        arp = con.execute("SELECT ts, target, ms, macs FROM arp WHERE iface=? ORDER BY ts DESC LIMIT 1",
                          (iface,)).fetchone()
        gw = iface_gateway(iface) or (arp["target"] if arp else None)
        macs = csv_list(arp["macs"]) if arp and arp["macs"] else []
        if not macs and gw:
            m = re.search(r"lladdr ([0-9a-f:]{17})", run(["ip", "neigh", "show", gw, "dev", iface])[1])
            macs = [m.group(1)] if m else []
        _, dns_out, _ = run(["nmcli", "-g", "IP4.DNS", "device", "show", iface])
        dns = [x for x in dns_out.replace("|", "\n").split() if x]
        if not dns:
            r = con.execute("SELECT server FROM dns WHERE iface=? ORDER BY ts DESC LIMIT 1",
                            (iface,)).fetchone()
            dns = [r[0]] if r else []
        lease = con.execute("SELECT ts, server, ip, lease_s, expiry FROM leases WHERE iface=? "
                            "ORDER BY ts DESC LIMIT 1", (iface,)).fetchone()
        wifi = con.execute("SELECT ts, ssid, bssid, signal_dbm, freq_mhz, tx_mbps FROM wifi "
                           "ORDER BY ts DESC LIMIT 1").fetchone() if iface.startswith("wl") else None
        speed, duplex = link_speed(con, iface)
        ip6 = iface_ipv6(iface) or csv_list(meta_get(con, f"ipv6:{iface}", "") or "")
        out.append({
            "iface": iface, "ip": ip, "prefix": prefix, "dns": dns, "ipv6": ip6,
            "link_speed": speed, "duplex": duplex,
            "router": gw, "router_macs": [{"mac": m, "vendor": vendor(m)} for m in macs],
            "router_arp": dict(arp) if arp else None,
            "lease": dict(lease) if lease else None,
            "wifi": dict(wifi) if wifi else None})
    last = con.execute("SELECT MAX(ts) FROM dhcp").fetchone()[0]
    dhcp = None
    if last:
        rows = [dict(r) for r in con.execute(
            "SELECT server, server_mac, offered_ip, router, dns, lease_s, ms, error FROM dhcp "
            "WHERE ts=?", (last,))]
        for r in rows:
            r["vendor"] = vendor(r["server_mac"])
        seen = [r[0] for r in con.execute("SELECT DISTINCT server FROM dhcp WHERE ts>=? AND "
                                          "server IS NOT NULL ORDER BY server", (start,))]
        dhcp = {"ts": last, "offers": [r for r in rows if not r["error"]], "seen": seen}
    ts_ip = ["100.64.0.1"] if SIMULATED else run(["tailscale", "ip", "-4"], timeout=5)[1].split()
    return jsonify(ifaces=out, dhcp=dhcp, now=now, role=role(conf),
                   devices=con.execute("SELECT COUNT(*) FROM devices").fetchone()[0],
                   tailscale=ts_ip[0] if ts_ip else None)


@app.route("/api/series")
def api_series():
    hours = float(request.args.get("hours", 6))
    con, now = db(), clock()
    start = now - hours * 3600 if hours > 0 else window(con)[0]
    bucket = max(1.0, (now - start) / 500)
    rows = con.execute(
        "SELECT iface, target, CAST((ts-?)/? AS INT) b, AVG(rtt_ms), MAX(rtt_ms), "
        "100.0*SUM(rtt_ms IS NULL)/COUNT(*) FROM pings WHERE ts>=? GROUP BY 1,2,3 ORDER BY 3",
        (start, bucket, start)).fetchall()
    series = {}
    for iface, target, b, avg, mx, loss in rows:
        s = series.setdefault(f"{iface} → {target}", {"x": [], "avg": [], "max": [], "loss": []})
        s["x"].append(start + b * bucket)
        s["avg"].append(round(avg, 1) if avg is not None else None)
        s["max"].append(round(mx, 1) if mx is not None else None)
        s["loss"].append(round(loss, 1))
    shade = [{"start": a, "end": b, "kind": k}
             for a, b, k in all_test_windows(con, load_conf(), start)[0] if b >= start]
    shade += [{"start": e["ts_start"], "end": ev_end(e, now), "kind": "monitor's Wi-Fi stuck"}
              for e in con.execute("SELECT ts_start, ts_end FROM events WHERE kind='wifi_stuck' "
                                   "AND (ts_end IS NULL OR ts_end>=?)", (start,))]
    wifi = [dict(r) for r in con.execute(
        "SELECT ts, signal_dbm, bssid FROM wifi WHERE ts>=? ORDER BY ts", (start,))]
    speed = [dict(r) for r in con.execute(
        "SELECT ts, iface, down_mbps, up_mbps FROM speedtests WHERE ts>=? AND error IS NULL "
        "ORDER BY ts", (start,))]
    speed += [dict(r) for r in con.execute(
        "SELECT ts, 'backhaul' iface, from_peer_mbps down_mbps, to_peer_mbps up_mbps "
        "FROM backhaul WHERE ts>=? AND error IS NULL ORDER BY ts", (start,))]
    dns = [dict(r) for r in con.execute(
        "SELECT CAST((ts-?)/? AS INT)*?+? ts, AVG(ms) ms, 100.0*SUM(ms IS NULL)/COUNT(*) fail "
        "FROM dns WHERE ts>=? GROUP BY 1 ORDER BY 1",
        (start, bucket * 5, bucket * 5, start, start))]
    return jsonify(series=series, wifi=wifi, speed=speed, dns=dns, shade=shade, start=start,
                   end=now)


@app.route("/api/info")
def api_info():
    con, conf = db(), load_conf()
    start, now = window(con)
    speed, duplex = link_speed(con, "eth0")
    return jsonify(unit=unit_name(), role=role(conf), eth0_ip=iface_ipv4("eth0")[0],
                   eth0_speed=speed, eth0_duplex=duplex,
                   job_id=conf["general"]["job_id"], site=conf["general"]["site"],
                   test_start=start, now=now, version=app_version())


@app.route("/api/tests")
def api_tests():
    """This unit's own speed/backhaul test windows, for the linked unit to leave out."""
    since = float(request.args.get("since", 0))
    return jsonify([{"start": a, "end": b, "kind": k} for a, b, k in test_windows(db(), since)])


@app.route("/api/outages")
def api_outages():
    con, now = db(), clock()
    since = float(request.args.get("since", 0))
    rows = [dict(e) for e in con.execute(
        "SELECT * FROM events WHERE ts_start>=? AND kind IN (?,?,?) ORDER BY ts_start",
        (since,) + OUTAGE_KINDS)]
    for e in rows:
        e["end"] = ev_end(e, now)
    return jsonify(rows)


@app.route("/api/events")
def api_events():
    con = db()
    rows = [dict(r) for r in con.execute("SELECT * FROM events ORDER BY ts_start DESC LIMIT 200")]
    return jsonify(rows)


# ------------------------------------------------------------------ pages
@app.route("/")
def dashboard():
    con = db()
    conf = load_conf()
    start, now = window(con)
    events = con.execute("SELECT * FROM events ORDER BY ts_start DESC LIMIT 50").fetchall()
    return render_template("dashboard.html", g=conf["general"], start=start, now=now,
                           events=events, ev_end=ev_end)


@app.route("/setup", methods=["GET", "POST"])
def setup():
    msg, failed = "", False
    if request.method == "POST":
        f = request.form
        if f.get("action") == "wifi":
            cmd = ["sudo", "/usr/local/bin/ccmon-wifi", "--stdin"]
            if f.get("hidden"):
                cmd.append("--hidden")
            try:  # "--" so an SSID that starts with a dash isn't read as an option
                r = subprocess.run(cmd + ["--", f.get("ssid", "")], input=f.get("password", ""),
                                   capture_output=True, text=True, timeout=120)
                msg, failed = (r.stdout + r.stderr).strip(), r.returncode != 0
            except subprocess.TimeoutExpired:
                subprocess.run(["sudo", "/usr/local/bin/ccmon-wifi", "--remove"],
                               capture_output=True, timeout=30)
                msg, failed = "Not connected: joining took more than 2 minutes, so it was stopped "\
                              "and nothing was saved.", True
            except OSError as e:
                msg, failed = f"Not connected: couldn't run the Wi-Fi tool ({e}).", True
            msg = msg or "Not connected: no response from the Wi-Fi tool."
        elif f.get("action") == "reset":
            r = subprocess.run(["sudo", "/usr/local/bin/ccmon-reset", "--yes",
                                "--customer", f.get("customer", ""), "--job", f.get("job", ""),
                                "--site", f.get("site", ""), "--role", f.get("role", "gateway"),
                                "--peers", f.get("peers", "")],
                               capture_output=True, text=True, timeout=60)
            msg = (r.stdout + r.stderr).strip() or "Reset done."
            failed = r.returncode != 0
        elif f.get("action") == "nowifi":
            r = subprocess.run(["sudo", "/usr/local/bin/ccmon-wifi", "--remove"],
                               capture_output=True, text=True, timeout=30)
            msg = (r.stdout + r.stderr).strip()
    conf = load_conf()
    return render_template("setup.html", g=conf["general"], msg=msg, failed=failed,
                           wifi=wifi_status(conf))


def stuck_wifi(con, conf, events, ifaces, start, now):
    """{wifi iface: [(start, end)]} when the monitor's own Wi-Fi passed no traffic: what
    the pinger logged live (wifi_stuck events), plus the same rule applied to the
    recorded pings, so data from before the live check existed is handled too."""
    min_s = float(conf["ping"]["wifi_stuck_s"])
    out = {}
    for iface in [i for i in ifaces if i.startswith("wl")]:
        found = [(a, b, "") for a, b in wifi_stuck_periods(con, iface, start, now, min_s)] \
            if min_s > 0 else []
        found += [(e["ts_start"], e["end"], "") for e in events
                  if e["kind"] == "wifi_stuck" and e["iface"] == iface]
        if found:
            out[iface] = [(a, b) for a, b, _ in merge_windows(found)]
    return out


def tag_events(events, tests, stuck):
    """Mark outages that were the monitor's own doing, so they're listed but not counted:
    ones that happened inside a speed/backhaul test and didn't outlast it, and Wi-Fi
    outages (and its late address renewals) while the monitor's own Wi-Fi was stuck
    or being reset."""
    for e in events:
        e.setdefault("during", None)
        if e["kind"] in ("dhcp_renew_late", "dhcp_lease_lost", "wifi_ipv6_lost") and any(
                a <= e["ts_start"] <= b for a, b in stuck.get(e["iface"], [])):
            e["during"] = "monitor's Wi-Fi stuck"  # a stuck link can't renew its address
        if e["kind"] not in OUTAGE_KINDS + V6_KINDS:
            continue
        w = tests.covers(e["ts_start"], e["end"])
        if w:
            e["during"] = w[2]
        elif e["iface"].startswith("wl") and (
                any(a - 5 <= e["ts_start"] <= b + 60 for a, b in stuck.get(e["iface"], []))
                or (e.get("detail") or "").startswith("monitor reset its own Wi-Fi")):
            e["during"] = "monitor's Wi-Fi stuck"
    return events


def counted(evs):
    return [e for e in evs if not e.get("during")]


def link_check(con, start):
    """Was this unit's cable slow (under 1000 Mb/s or half duplex) at any time in the test?"""
    speed, duplex = link_speed(con, "eth0")
    slow = [(speed, duplex)] if link_is_slow(speed, duplex) else []
    for (detail,) in con.execute("SELECT detail FROM events WHERE kind='link_speed_change' AND "
                                 "iface='eth0' AND ts_start>=?", (start,)):
        for sp, dx in re.findall(r"(\d+) Mb/s (\w+) duplex", detail or ""):
            if link_is_slow(int(sp), dx):
                slow.append((int(sp), dx))
    worst = min(slow) if slow else None
    return {"speed": speed, "duplex": duplex, "slow": bool(slow),
            "worst": f"{worst[0]} Mbps{' half duplex' if worst[1] == 'half' else ''}" if worst else None}


def build_report(con):
    start, now = window(con)
    span = max(1, now - start)
    conf = load_conf()
    events = [dict(e) for e in con.execute(
        "SELECT * FROM events WHERE ts_start>=? ORDER BY ts_start", (start,))]
    for e in events:
        e["end"] = ev_end(e, now)
        e["dur"] = e["end"] - e["ts_start"]
    ifaces = [r[0] for r in con.execute("SELECT DISTINCT iface FROM pings WHERE ts>=?", (start,))]
    wins, peer_ok = all_test_windows(con, conf, start)
    tests = Windows(wins)
    stuck = stuck_wifi(con, conf, events, ifaces, start, now)
    tag_events(events, tests, stuck)

    per_iface = {}
    for iface in ifaces:
        outs = [e for e in events if e["iface"] == iface and e["kind"] in OUTAGE_KINDS]
        real = counted(outs)
        down = sum(e["dur"] for e in real if e["kind"] != "link_down")
        mine = Windows([(a, b, "stuck") for a, b in stuck.get(iface, [])])
        stuck_s = sum(b - a for a, b in stuck.get(iface, []))
        targets = []
        for (t,) in con.execute("SELECT DISTINCT target FROM pings WHERE iface=? AND ts>=?",
                                (iface, start)):
            rtts, skipped = [], 0
            for ts, rtt in con.execute("SELECT ts, rtt_ms FROM pings WHERE iface=? AND target=? "
                                       "AND ts>=? ORDER BY ts", (iface, t, start)):
                if tests.find(ts) or mine.find(ts):
                    skipped += 1
                else:
                    rtts.append(rtt)
            ok = sorted(r for r in rtts if r is not None)
            targets.append({
                "target": t, "n": len(rtts), "skipped": skipped,
                "loss": 100.0 * (len(rtts) - len(ok)) / len(rtts) if rtts else None,
                "median": statistics.median(ok) if ok else None,
                "p95": ok[int(len(ok) * 0.95) - 1] if len(ok) > 20 else None,
                "jitter": jitter(rtts)})
        per_iface[iface] = {
            "outages": outs, "count": len([e for e in real if e["kind"] != "link_down"]),
            "down": down, "longest": max([e["dur"] for e in real] or [0]),
            "avail": 100.0 * (1 - down / max(1, span - stuck_s)), "targets": targets,
            "stuck": stuck_s}
    test_s = sum(min(b, now) - max(a, start) for a, b, _ in wins if b > start and a < now)
    tests_info = {"n": len([w for w in test_windows(con, start)]), "seconds": test_s,
                  "peer_ok": peer_ok, "linked": bool(csv_list(conf["general"]["peers"]))}

    speed = {}
    for iface in ifaces:
        rows = con.execute("SELECT down_mbps, up_mbps FROM speedtests WHERE iface=? AND ts>=? "
                           "AND error IS NULL", (iface, start)).fetchall()
        if rows:
            d = sorted(r[0] for r in rows if r[0] is not None)
            u = sorted(r[1] for r in rows if r[1] is not None)
            speed[iface] = {"n": len(rows), "down": (d[0], statistics.median(d), d[-1]) if d else None,
                            "up": (u[0], statistics.median(u), u[-1]) if u else None}
    dns_rows = con.execute("SELECT ms FROM dns WHERE ts>=?", (start,)).fetchall()
    dns_ok = sorted(r[0] for r in dns_rows if r[0] is not None)
    dns = {"n": len(dns_rows), "median": statistics.median(dns_ok) if dns_ok else None,
           "fail": 100.0 * (len(dns_rows) - len(dns_ok)) / len(dns_rows) if dns_rows else None}
    wifi_rows = con.execute("SELECT signal_dbm, bssid, freq_mhz FROM wifi WHERE ts>=?",
                            (start,)).fetchall()
    sig = sorted(r[0] for r in wifi_rows if r[0] is not None)
    wifi = {"n": len(wifi_rows), "median": statistics.median(sig) if sig else None,
            "worst": sig[0] if sig else None,
            "aps": sorted({r[1] for r in wifi_rows if r[1]}),
            "roams": len([e for e in events if e["kind"] == "wifi_roam"])} if wifi_rows else None
    devices = con.execute("SELECT COUNT(*) FROM devices").fetchone()[0]
    bh = con.execute("SELECT to_peer_mbps, from_peer_mbps, peer FROM backhaul WHERE ts>=? "
                     "AND error IS NULL", (start,)).fetchall()
    bh_fail = con.execute("SELECT COUNT(*) FROM backhaul WHERE ts>=? AND error IS NOT NULL",
                          (start,)).fetchone()[0]
    backhaul = None
    if bh or bh_fail:
        worst = sorted(min(a, b) for a, b, _ in bh if a is not None and b is not None)
        backhaul = {"n": len(bh), "fail": bh_fail, "peer": bh[0][2] if bh else "",
                    "median": statistics.median(worst) if worst else None,
                    "min": worst[0] if worst else None}

    net = address_checks(con, start, counted(events))
    my_role = role(conf)
    combined = combine(conf, my_role, events, start, tests)
    link = link_check(con, start)
    peer_link = (combined or {}).get("peer_link") or {}
    link["peer_slow"] = bool(peer_link.get("slow"))
    link["peer_speed"] = peer_link.get("speed")
    if speed:
        for s in speed.values():
            s["limited"] = link["slow"]
    if backhaul:
        backhaul["limited"] = link["slow"] or link["peer_slow"]
    ipv6 = ipv6_summary(con, events, per_iface)
    monitor = monitor_findings(link, per_iface, stuck, events, con, start, my_role, backhaul)
    findings = diagnose(per_iface, counted(events), my_role, backhaul, combined, net, ipv6)
    return dict(start=start, end=now, span=span, per_iface=per_iface, speed=speed, dns=dns,
                wifi=wifi, devices=devices, events=events, findings=monitor + findings,
                role=my_role, backhaul=backhaul, combined=combined, net=net, link=link,
                tests=tests_info, ipv6=ipv6,
                stuck={i: [{"start": a, "end": b} for a, b in p] for i, p in stuck.items()},
                other=[e for e in events if e["kind"] not in OUTAGE_KINDS + V6_KINDS])


def monitor_findings(link, per_iface, stuck, events, con, start, my_role, backhaul):
    """Notes about the monitor itself (its cable, its own Wi-Fi), shown before the network
    findings so nobody mistakes them for the customer's network."""
    f = []
    if link["slow"]:
        lim = "speed test" if my_role == "gateway" else "backhaul"
        f.append(("monitor", f"Our monitor's network cable connected at only {link['worst']}. "
                             f"Its {lim} results below are limited by that cable or port, not by "
                             "your internet service or network, so we've marked them. The "
                             "other measurements (outages, delay, loss) are not affected."))
    elif backhaul and link["peer_slow"]:
        f.append(("monitor", f"The router unit's network cable connected at only "
                             f"{link['peer_speed']} Mbps, so the backhaul figures below are "
                             "limited by that cable, not by your mesh network."))
    for iface, periods in stuck.items():
        total = sum(b - a for a, b in periods)
        resets = len([e for e in events if e["kind"] == "wifi_reset" and e["iface"] == iface])
        sig = sorted(r[0] for r in con.execute(
            "SELECT signal_dbm FROM wifi WHERE ts>=? AND signal_dbm IS NOT NULL", (start,)))
        med = sig[len(sig) // 2] if sig else None
        text = (f"Our monitor's own Wi-Fi stopped passing traffic {len(periods)} time(s), "
                f"{fmt_dur(total)} in total, while its wired connection through the same spot "
                "kept working. "
                + (f"We reset it {resets} time(s). " if resets else "")
                + "This was most likely the monitor itself, not your network, so we've left "
                  "that time out of the Wi-Fi figures.")
        if med is not None and med > -35:
            text += (f" Its Wi-Fi signal was very strong ({med:.0f} dBm), which means it sat "
                     "right next to the access point; that close, a Wi-Fi radio can overload.")
        f.append(("monitor", text))
    return f


def ipv6_summary(con, events, per_iface, iface="eth0"):
    """IPv6 on the cable: in use or not, outages while IPv4 worked, the address range going
    missing or changing, and loss. None for data from before the IPv6 check existed."""
    checked = meta_get(con, f"ipv6:{iface}")
    v6t = [t for t in per_iface.get(iface, {}).get("targets", []) if is_v6(t["target"])]
    if checked is None and not v6t:
        return None
    pick = lambda kind: [e for e in events if e["kind"] == kind and e["iface"] == iface]
    down, lost = counted(pick("ipv6_down")), pick("ipv6_lost")
    v4 = [t["loss"] for t in per_iface.get(iface, {}).get("targets", [])
          if t["target"] != "gateway" and not is_v6(t["target"]) and t["loss"] is not None]
    v6 = [t["loss"] for t in v6t if t["loss"] is not None]
    return {"in_use": bool(v6t or checked or lost),
            "ranges": csv_list(checked or meta_get(con, f"ipv6_last:{iface}", "") or ""),
            "down": len(down), "down_s": sum(e["dur"] for e in down),
            "longest": max([e["dur"] for e in down] or [0]),
            "lost": len(lost), "lost_s": sum(e["dur"] for e in lost),
            "changes": len(pick("ipv6_prefix_change")),
            "loss": min(v6) if v6 else None, "v4_loss": min(v4) if v4 else None,
            "wifi": wifi_ipv6_summary(con, events, per_iface)}


def wifi_ipv6_summary(con, events, per_iface):
    """IPv6 on the monitor's Wi-Fi: in use or not, and how often it went missing while the
    cable kept it. None without Wi-Fi, or for data from before Wi-Fi IPv6 was tracked."""
    wl = next((i for i in per_iface if i.startswith("wl")), None)
    checked = meta_get(con, f"ipv6:{wl}") if wl else None
    if checked is None:
        return None
    lost = counted([e for e in events if e["kind"] == "wifi_ipv6_lost" and e["iface"] == wl])
    last = meta_get(con, f"ipv6_last:{wl}", "") or ""
    return {"iface": wl, "in_use": bool(checked or last or lost),
            "lost": len(lost), "lost_s": sum(e["dur"] for e in lost)}


def ipv6_findings(v6):
    """Findings about IPv6 (problems only). Calls use IPv6 first when a home has it, so it
    can break calls on its own while IPv4, web pages and our other checks look fine."""
    f = []
    if not v6 or not v6["in_use"]:
        return f
    why = ("Teams, Zoom and most phones and laptops use IPv6 (the newer way of connecting to "
           "the internet) first when a home has it, so calls can freeze or drop even while web "
           "pages still load.")
    if v6["down"]:
        f.append(("isp", f"{v6['down']} time(s) the internet stopped working over IPv6 while the "
                         f"older connection type (IPv4) kept working (total {fmt_dur(v6['down_s'])}, "
                         f"longest {fmt_dur(v6['longest'])}). {why} That points to the router's "
                         "IPv6 settings or the internet provider's IPv6 service."))
    if v6["lost"]:
        f.append(("isp", f"Your network lost its IPv6 addresses {v6['lost']} time(s) "
                         f"(total {fmt_dur(v6['lost_s'])}). Devices fall back to IPv4, and calls "
                         "that were using IPv6 drop. This usually means the router didn't renew "
                         "IPv6 from the internet provider, often after a modem restart."))
    w = v6.get("wifi")
    if w and w["lost"]:
        f.append(("wifi", f"Our monitor's Wi-Fi lost its IPv6 addresses {w['lost']} time(s) "
                          f"(total {fmt_dur(w['lost_s'])}) while the wired connection kept them. "
                          "Phones and laptops on Wi-Fi then fall back to IPv4, and calls that "
                          "were using IPv6 drop. That points to the mesh Wi-Fi not passing on "
                          "the router's IPv6 setup messages, not to the internet provider."))
    if v6["changes"]:
        f.append(("isp", f"Your internet provider changed the home's IPv6 address range "
                         f"{v6['changes']} time(s). Calls and other connections open at that "
                         "moment can drop."))
    v4_fine = v6["v4_loss"] is None or v6["v4_loss"] < (v6["loss"] or 0) / 2
    if not v6["down"] and v6["loss"] is not None and v6["loss"] > 1 and v4_fine:
        f.append(("loss", f"Over IPv6, {v6['loss']:.1f}% of our checks to the internet got no "
                          "answer, far more than over IPv4. " + why))
    return f


def address_checks(con, start, events):
    """Summaries of the DHCP server check, this unit's own lease, and the gateway ARP check."""
    count = lambda kind: len([e for e in events if e["kind"] == kind])
    out = {"multi": count("dhcp_multi_server"), "no_answer": count("dhcp_no_answer"),
           "lost": count("dhcp_lease_lost"), "late": count("dhcp_renew_late"),
           "arp_conflict": count("gateway_arp_conflict")}

    rows = con.execute("SELECT ts, server, ms, error FROM dhcp WHERE ts>=?", (start,)).fetchall()
    out["dhcp"] = None
    if rows:
        ms = sorted(r[2] for r in rows if r[2] is not None)
        servers = sorted({r[1] for r in rows if r[1]})
        out["dhcp"] = {"checks": len({r[0] for r in rows}), "servers": servers,
                       "failed": len({r[0] for r in rows if r[3]}),
                       "median": statistics.median(ms) if ms else None}

    rows = con.execute("SELECT ts, iface, server, lease_s FROM leases WHERE ts>=? ORDER BY ts",
                       (start,)).fetchall()
    out["lease"] = None
    if rows:
        first = {}
        for r in rows:
            first.setdefault(r[1], r[0])
        renew = [r for r in rows if r[0] != first[r[1]]]  # first row per interface = first sight
        outs = [e for e in events if e["kind"] in OUTAGE_KINDS and e["kind"] != "link_down"]
        near = [e for e in outs if any(r[1] == e["iface"] and e["ts_start"] - 60 <= r[0] <= e["end"] + 60
                                       for r in renew)]
        out["lease"] = {"renewals": len(renew), "lease_s": rows[-1][3], "server": rows[-1][2],
                        "near_outage": len(near)}

    gw = [e for e in events if e["kind"] == "gateway_down" and e["iface"] == "eth0" and e["dur"] >= 3]
    states = [arp_state(con, e["iface"], e["ts_start"], e["end"]) for e in gw]
    out["arp"] = {"outages": len(gw), "alive": states.count("alive"), "silent": states.count("silent")}
    return out


def overlaps(a, others, slack=5):
    return any(o["ts_start"] - slack <= a["end"] and a["ts_start"] <= o["end"] + slack for o in others)


def verdict_of(e, combined):
    """The combined-view verdict for one of this unit's events, if the units are linked."""
    if not combined or combined.get("error"):
        return None
    for inc in combined["incidents"]:
        if any(i.get("id") == e.get("id") and i["ts_start"] == e["ts_start"] for i in inc["items"]):
            return inc["verdict"]
    return None


def address_findings(net):
    """Findings from the DHCP, lease and ARP checks (problems only)."""
    f = []
    if not net:
        return f
    d, lease, arp = net["dhcp"], net["lease"], net["arp"]
    if net["multi"]:
        names = " and ".join(d["servers"]) if d and len(d["servers"]) > 1 else "two devices"
        f.append(("gateway", f"More than one device on your network was handing out network "
                             f"addresses (DHCP): {names}. Devices can end up on the wrong network "
                             "or behind two routers (double NAT), a common cause of dropped video "
                             "calls. Usually one of them should be switched to bridge mode."))
    if net["no_answer"]:
        f.append(("gateway", f"{net['no_answer']} time(s) the network's address server (DHCP) didn't "
                             "answer our check. Devices that connect or reconnect at those moments "
                             "can't get online until it recovers."))
    if net["lost"]:
        f.append(("gateway", f"The monitor lost its own network address {net['lost']} time(s) while "
                             "still connected. Other devices were likely affected the same way."))
    elif net["late"]:
        f.append(("loss", f"The monitor was slow to renew its network address {net['late']} time(s). "
                          "That's a sign the address server (DHCP) was struggling."))
    if lease and lease["near_outage"]:
        f.append(("gateway", f"{lease['near_outage']} outage(s) started within a minute of the monitor "
                             "renewing its network address. If drops keep lining up with renewals, "
                             "the address server or its lease settings are worth checking."))
    if net["arp_conflict"]:
        f.append(("gateway", f"{net['arp_conflict']} time(s) two devices answered for the router's "
                             "address. Traffic can go to the wrong device and drop. Usually a second "
                             "router, or a device set to the router's address by mistake."))
    def of(n):
        return ("Every time the router stopped answering" if n == arp["outages"] else
                f"In {n} of the {arp['outages']} times the router stopped answering")
    if arp["alive"]:
        f.append(("gateway", f"{of(arp['alive'])}, it still answered basic network checks (ARP). It "
                             "was powered on and connected but not responding normally, a sign of an "
                             "overloaded or failing router rather than a power or cable problem."))
    if arp["silent"]:
        f.append(("gateway", f"{of(arp['silent'])}, it didn't answer basic network checks (ARP) "
                             "either, so it was off or rebooting, or the connection to it was cut."))
    return f


def diagnose(per_iface, events, my_role="gateway", backhaul=None, combined=None, net=None,
             ipv6=None):
    """Plain-language findings for this unit, following the call-drop runbook (Track B)."""
    f = []
    eth = [e for e in events if e["iface"] == "eth0" and e["kind"] in OUTAGE_KINDS and e["dur"] >= 3]
    wl = [e for e in events if e["iface"].startswith("wl") and e["kind"] in OUTAGE_KINDS and e["dur"] >= 3]
    inet = [e for e in eth if e["kind"] == "internet_down"]
    gw = [e for e in eth if e["kind"] == "gateway_down"]
    total = lambda evs: fmt_dur(sum(e["dur"] for e in evs))
    if my_role == "satellite":
        linked = bool(combined and not combined.get("error"))
        if linked:  # let the router unit's data decide what each event was
            router = [e for e in gw if verdict_of(e, combined) == "router"]
            gw = [e for e in gw if verdict_of(e, combined) != "router"]
            isp = [e for e in inet if verdict_of(e, combined) == "isp"]
            inet = [e for e in inet if verdict_of(e, combined) != "isp"]
            if router:
                f.append(("gateway", f"{len(router)} time(s) this unit lost the main router because the "
                                     "router itself went down (the router unit saw it too). See the "
                                     "whole-home view."))
            if isp:
                f.append(("isp", f"{len(isp)} internet outage(s) here matched the router unit, so the "
                                 "internet line was the cause, not the mesh."))
        if gw:
            f.append(("gateway", f"This unit, plugged into a mesh satellite, lost contact with the main "
                                 f"router {len(gw)} time(s) (total {total(gw)}). When the router itself "
                                 "stays up, that is the link between mesh units (backhaul) dropping, "
                                 "often a wireless backhaul or a 5 GHz channel change."))
        if inet:
            f.append(("isp", f"From the satellite, the internet was unreachable {len(inet)} time(s) while "
                             "the main router still answered."
                             + ("" if linked else " Compare with the router unit's report: if it saw the "
                                                  "same times, the internet line is the cause.")))
        if backhaul and backhaul["median"] is not None and not backhaul.get("limited"):
            slow = backhaul["min"] < 50
            f.append(("loss" if slow else "clean",
                      f"Backhaul speed between this satellite and the main router was typically "
                      f"{backhaul['median']:.0f} Mbps (lowest {backhaul['min']:.0f} Mbps)."
                      + (" Dips that low will be felt by everyone on this satellite. A wired "
                         "backhaul or moving the satellite closer would help." if slow else "")))
    else:
        if inet:
            f.append(("isp", f"The internet connection dropped {len(inet)} time(s) while the router "
                             f"itself stayed reachable (total {total(inet)}). That points to the internet "
                             "service, the modem/ONT, or the cable between the modem and the router. "
                             "These timestamps can go straight to the ISP."))
        if gw:
            f.append(("gateway", f"The main router stopped answering on its wired port {len(gw)} time(s). "
                                 "That usually means the router rebooted, hung, or lost power."))
    if wl:
        solo = [e for e in wl if not overlaps(e, eth)]
        if solo:
            f.append(("wifi", f"Wi-Fi lost its connection {len(solo)} time(s) while the wired "
                              "connection was fine. That points to Wi-Fi coverage at this spot, "
                              "not the internet service."))
    f += address_findings(net)
    f += ipv6_findings(ipv6)
    tgt = [t for p in per_iface.values() for t in p["targets"]
           if t["loss"] and t["loss"] > 1 and not is_v6(t["target"])]
    if tgt and not (inet or gw or f):
        f.append(("loss", "No full outages, but packet loss above 1% was measured. Video calls "
                          "notice loss well before web browsing does."))
    jit = [t for p in per_iface.values() for t in p["targets"] if t["jitter"] and t["jitter"] > 30
           and t["target"] != "gateway"]
    if jit:
        f.append(("jitter", "Latency varied a lot (jitter above 30 ms). That can make calls "
                            "choppy even when the connection never fully drops."))
    if not f:
        f.append(("clean", "No outages or significant packet loss were recorded at this spot during "
                           "the monitoring window. If calls still dropped, the cause is more likely "
                           "on the device or in the app (VPN, drivers, app settings)."))
    return f


VERDICTS = {
    "isp": ("Internet line (ISP / modem / ONT)", "Runbook Priority 0. Hand these times to the ISP."),
    "router": ("Main router rebooted or hung", "Check power and the router's event history."),
    "backhaul": ("Satellite lost its link to the main router", "Runbook Priority 1: wired backhaul, DFS channels."),
    "sat_only": ("Internet lost at the satellite only", "Unusual. Check the satellite and router load."),
    "gw_only": ("Internet lost at the router only", "Satellite unit didn't see it. Treat as internet line, verify."),
}


def combine(conf, my_role, events, start, tests=None):
    """Line up this unit's outages with a peer unit's: the runbook's Logger A / Logger B table."""
    peers = csv_list(conf["general"]["peers"])
    if not peers:
        return None
    peer = peers[0]
    try:
        info = fetch_peer(peer, "/api/info")
        peer_ev = fetch_peer(peer, f"/api/outages?since={start}")
    except Exception as e:
        return {"error": f"Couldn't reach the other unit ({peer}): {e}", "peer": peer}
    if info.get("role") == my_role:
        return {"error": f"Both units are set to the '{my_role}' role. Set one to gateway "
                         "and one to satellite.", "peer": peer}
    for e in peer_ev:
        e["dur"] = e["end"] - e["ts_start"]
    if tests:  # the same test windows (both units') apply to the peer's events
        tag_events(peer_ev, tests, {})
    mine = [e for e in counted(events) if e["iface"] == "eth0" and e["kind"] in OUTAGE_KINDS]
    theirs = [e for e in counted(peer_ev) if e["iface"] == "eth0" and e["kind"] in OUTAGE_KINDS]
    A, B = (mine, theirs) if my_role == "gateway" else (theirs, mine)
    for e in A:
        e["unit"] = "A"
    for e in B:
        e["unit"] = "B"
    incidents = []  # cluster overlapping outages from both units
    for e in sorted(A + B, key=lambda x: x["ts_start"]):
        if incidents and e["ts_start"] <= incidents[-1]["end"] + 5:
            inc = incidents[-1]
            inc["end"] = max(inc["end"], e["end"])
            inc["items"].append(e)
        else:
            incidents.append({"start": e["ts_start"], "end": e["end"], "items": [e]})
    counts = {}
    for inc in incidents:
        a = {e["kind"] for e in inc["items"] if e["unit"] == "A"}
        b = {e["kind"] for e in inc["items"] if e["unit"] == "B"}
        if "gateway_down" in a or "link_down" in a:
            v = "router"
        elif "internet_down" in a:
            v = "isp" if b else "gw_only"
        elif "gateway_down" in b or "link_down" in b:
            v = "backhaul"
        else:
            v = "sat_only"
        inc.update(verdict=v, a=", ".join(EVENT_LABELS[k] for k in sorted(a)) or "Clean",
                   b=", ".join(EVENT_LABELS[k] for k in sorted(b)) or "Clean",
                   dur=inc["end"] - inc["start"])
        counts[v] = counts.get(v, 0) + 1
    sp, dx = info.get("eth0_speed"), info.get("eth0_duplex")
    return {"peer_link": {"speed": sp, "duplex": dx, "slow": link_is_slow(sp, dx)},
            "peer": peer, "peer_role": info.get("role"), "peer_site": info.get("site", ""),
            "peer_start": info.get("test_start"), "incidents": incidents, "counts": counts,
            "skew": abs((info.get("now") or clock()) - clock())}


app.jinja_env.globals["verdicts"] = VERDICTS


@app.route("/report")
def report():
    con = db()
    conf = load_conf()
    return render_template("report.html", g=conf["general"], r=build_report(con))


@app.route("/api/report")
def api_report():
    """The report's numbers as JSON (used by tools/replay_export.py --check)."""
    return Response(dumps(build_report(db())), mimetype="application/json")


@app.route("/export.zip")
def export():
    con = db()
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for table in ("events", "pings", "speedtests", "dns", "wifi", "devices", "backhaul",
                      "dhcp", "leases", "arp", "meta"):
            s = io.StringIO()
            cur = con.execute(f"SELECT * FROM {table}")
            w = csv.writer(s)
            w.writerow([d[0] for d in cur.description])
            w.writerows(cur)
            z.writestr(f"{table}.csv", s.getvalue())
    g = load_conf()["general"]
    name = f"ccmon-{g['job_id'] or 'export'}-{time.strftime('%Y%m%d-%H%M')}.zip"
    return Response(buf.getvalue(), mimetype="application/zip",
                    headers={"Content-Disposition": f"attachment; filename={name}"})


@app.route("/favicon.ico")
def favicon():
    return redirect("/static/logo.png")


if __name__ == "__main__":
    port = int(load_conf()["web"]["port"])
    try:
        from waitress import serve
        serve(app, host="0.0.0.0", port=port, threads=4)
    except ImportError:
        app.run(host="0.0.0.0", port=port)
