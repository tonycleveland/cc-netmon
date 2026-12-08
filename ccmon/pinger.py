"""1-second ping logger per interface (gateway + internet targets) with outage events.
On the cable it also pings internet targets over IPv6, while the network has IPv6.

One `ping` process per (interface, target). Outage state is derived from
"seconds since last good reply", so a crashed ping, a dead link and lost
packets all count the same way.
"""
import os
import re
import signal
import subprocess
import sys
import threading
import time

from common import (Alerter, active_interfaces, arp_state, connect, csv_list, fmt_dur,
                    fmt_span, fmt_ts, iface_gateway, iface_ipv6, iface_label, iface_ready,
                    load_conf, meta_set, parse_iw_link, role, run)

REPLY = re.compile(r"^\[(\d+\.\d+)\].*icmp_seq=(\d+).*time=([\d.]+) ms")
NOANSWER = re.compile(r"^\[(\d+\.\d+)\] no answer yet for icmp_seq=(\d+)")


def parse_ping_line(line):
    """One line of `ping -n -D -O` (IPv4 or IPv6) -> (timestamp, rtt ms) for a reply,
    (timestamp, None) for a lost ping ("no answer yet"), (None, None) for an
    "unreachable" message (no timestamp of its own), or None for anything else."""
    m = REPLY.match(line)
    if m:
        return float(m.group(1)), float(m.group(3))
    m = NOANSWER.match(line)
    if m:
        return float(m.group(1)), None
    if "unreachable" in line.lower():
        return None, None
    return None

conf = load_conf()
OUTAGE_S = float(conf["ping"]["outage_seconds"])
MIN_ALERT_S = float(conf["alerts"]["min_outage_seconds"])
INET_TARGETS = csv_list(conf["ping"]["targets"])
INET6_TARGETS = csv_list(conf["ping"]["targets6"])
WIFI_STUCK_S = float(conf["ping"]["wifi_stuck_s"])
alerter = Alerter(conf)
UNIT_ROLE = role(conf)


ARP_NOTE = {
    "alive": ("The router still answered basic network checks (ARP) the whole time, so "
              "the connection to it held and it was powered on, but it wasn't responding "
              "normally: likely overloaded or frozen rather than rebooting."),
    "silent": ("The router didn't answer basic network checks (ARP) either, so it was off "
               "or rebooting, or the connection to it was cut."),
}


def outage_alert(kind, iface, ts_start, ts_end, db=None):
    """Title + self-explanatory body for an outage that just ended."""
    dur, where = fmt_dur(ts_end - ts_start), iface_label(iface)
    wifi = not iface.startswith("eth")
    if kind == "ipv6_down":
        return (f"Internet over IPv6 down, {dur}",
                f"The internet couldn't be reached over IPv6 for {dur} on the {where}, while "
                f"IPv4 kept working.\n{fmt_span(ts_start, ts_end)}.\nTeams, Zoom and most "
                "phones and laptops use IPv6 first, so calls can freeze or drop while web pages "
                "still load. Points to the router's IPv6 settings or the ISP's IPv6 service.")
    if kind == "internet_down":
        title = f"Internet outage, {dur}"
        what = f"The internet was down for {dur} on the {where}."
        why = ("The router was still answering, so the problem is most likely the "
               "internet line, modem or ISP.")
    else:
        title = f"Lost the main router, {dur}"
        what = f"The monitor couldn't reach the main router for {dur} on the {where}."
        if wifi:
            why = ("If the wired connection stayed fine, this is a Wi-Fi coverage or "
                   "access-point problem, not the router.")
        elif UNIT_ROLE == "satellite":
            why = ("This unit is at a mesh satellite, so the link between the satellite "
                   "and the main router (backhaul) most likely dropped. If the router "
                   "unit sent the same alert, the router itself went down instead.")
        else:
            why = ("The router itself most likely rebooted or froze, or lost power. "
                   "Check its event history.")
        arp = arp_state(db, iface, ts_start, ts_end) if db else None
        if arp == "alive":    # the link held, so it wasn't backhaul, Wi-Fi or power
            why = ARP_NOTE["alive"]
        elif arp == "silent":
            why += " " + ARP_NOTE["silent"]
    return title, f"{what}\n{fmt_span(ts_start, ts_end)}.\n{why}"

buf, buf_lock = [], threading.Lock()
last_ok = {}          # (iface, role) -> ts of last good reply; "gateway" | "internet" | "internet6"
v6_since = {}         # iface -> when it got a public IPv6 address (absent: no IPv6 there)
v4_bad = {}           # iface -> last time the router or IPv4 internet was down there
started = {}          # iface -> start ts (grace period)
# Wi-Fi only: is it associated with an address? While it isn't, pings are not
# recorded and no router/internet outages are raised: that's "Wi-Fi not
# connected" (logged and alerted by the probe), not the router being down.
link_ok = {}          # iface -> bool


def is_wifi(iface):
    return iface.startswith("wl")


def record(ts, iface, target, rtt, role):
    if is_wifi(iface) and not link_ok.get(iface):
        return
    with buf_lock:
        buf.append((ts, iface, target, rtt))
        if rtt is not None:
            key = (iface, role)
            last_ok[key] = max(last_ok.get(key, 0), ts)


def ping_worker(iface, target_name, v6=False):
    """target_name is an IP or the literal 'gateway' (resolved each restart). With v6, an
    IPv6 internet target: pinged only while the interface has a public IPv6 address, so a
    home without IPv6 records nothing rather than endless "lost" rows."""
    role = "internet6" if v6 else "gateway" if target_name == "gateway" else "internet"
    while True:
        if v6 and not iface_ipv6(iface):
            v6_since.pop(iface, None)
            time.sleep(30)
            continue
        if v6:
            v6_since.setdefault(iface, time.time())
        target = iface_gateway(iface) if role == "gateway" else target_name
        if not target:
            record(time.time(), iface, "gateway", None, role)
            time.sleep(1)
            continue
        label = "gateway" if role == "gateway" else target
        proc = subprocess.Popen(
            ["ping"] + (["-6"] if v6 else []) +
            ["-n", "-D", "-O", "-i", "1", "-W", "1", "-I", iface, target],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
        recheck = 300 if role == "gateway" else 60 if v6 else None
        t_restart = time.time() + recheck if recheck else None
        gone = False
        for line in proc.stdout:
            r = parse_ping_line(line)
            if r:
                record(r[0] or time.time(), iface, label, r[1], role)
            # re-check the gateway IP every 5 minutes (DHCP may hand out a new one), and
            # IPv6 every minute (stop if the network stops handing out IPv6)
            if t_restart and time.time() > t_restart:
                if v6 and not iface_ipv6(iface):
                    gone = True
                    proc.kill()
                    break
                if role == "gateway" and iface_gateway(iface) != target:
                    proc.kill()
                    break
                t_restart = time.time() + recheck
        proc.wait()
        if not gone:
            record(time.time(), iface, label, None, role)
        time.sleep(1)


FLUSH_S = 10  # write pings in batches: fewer writes to the SD card. The dashboard's live
             # status looks at the last 30 s, so it still updates in time.


def flush(con):
    with buf_lock:
        rows = buf[:]
        buf.clear()
    if rows:
        con.executemany("INSERT INTO pings VALUES(?,?,?,?)", rows)
        con.commit()


def flusher():
    con = connect()
    while True:
        time.sleep(FLUSH_S)
        flush(con)


def on_stop(signum, frame):
    """Service stop or reboot: save the pings still waiting, so only a sudden power
    cut loses the last few seconds."""
    try:
        flush(connect())
    finally:
        sys.exit(0)


# ---------------------------------------------------------------- stuck Wi-Fi
# The Pi's Wi-Fi can look connected (iw shows an AP and signal) yet pass no traffic.
# In the 2026-12-04..07 home run that lasted 10.6 h, about a foot from the AP. If the
# router stops answering over Wi-Fi for WIFI_STUCK_S while the cable reaches it fine,
# the fault is the monitor's own Wi-Fi: log it, alert once, and reset it.
RESET_WAITS_S = (0, 120, 300, 900, 1800, 3600)  # before try 1, 2, 3...; then hourly
DRIVER_RELOAD_FROM = 3   # from the 3rd try, also reload the Wi-Fi driver
WIFI_DRIVERS = ("brcmfmac_wcc", "brcmfmac_cyw", "brcmfmac")  # Pi 5; dependents first
stuck = {}               # iface -> {"id", "start", "resets", "next", "last_reset", "detail"}
stuck_last = {}          # iface -> end of the last stuck incident (keeps its outage alert quiet)
resetting = set()


def wired_reaches_router(now):
    return any(now - last_ok.get((i, "gateway"), 0) <= OUTAGE_S
               for i in started if not is_wifi(i))


def wifi_link(iface):
    """(AP, signal dBm) as iw reports them; stale while the link is stuck."""
    w = parse_iw_link(run(["iw", "dev", iface, "link"])[1])
    return w["bssid"] or "?", w["signal"]


def reset_wifi(iface, n, ev_id, detail):
    """Reconnect the Wi-Fi (and from try DRIVER_RELOAD_FROM, reload the driver first)."""
    db = connect()
    name = conf["general"]["wifi_connection"]
    try:
        meta_set(db, "wifi_reset_at", time.time())  # the probe then knows the drop is ours
        how = "reconnect"
        if n >= DRIVER_RELOAD_FROM:
            how = "driver reload and reconnect"
            for mod in WIFI_DRIVERS:
                if os.path.exists(f"/sys/module/{mod}"):
                    run(["modprobe", "-r", mod], timeout=30)
            time.sleep(2)
            run(["modprobe", "brcmfmac"], timeout=30)
            time.sleep(8)  # let the adapter and NetworkManager come back
        run(["nmcli", "connection", "down", name], timeout=30)
        time.sleep(2)
        rc, out, err = run(["nmcli", "--wait", "45", "connection", "up", name], timeout=60)
        result = "reconnected" if rc == 0 else \
            "reconnect failed: " + (err or out).strip().replace("\n", " ")[:150]
        meta_set(db, "wifi_reset_at", time.time())
        db.execute("INSERT INTO events(ts_start,ts_end,kind,iface,detail) VALUES(?,?,?,?,?)",
                   (time.time(), time.time(), "wifi_reset", iface, f"try {n}: {how}; {result}"))
        db.execute("UPDATE events SET detail=? WHERE id=?",
                   (f"{detail}; reset {n} time(s)", ev_id))
        db.commit()
        print(f"{iface}: Wi-Fi reset try {n} ({how}): {result}", file=sys.stderr, flush=True)
    finally:
        resetting.discard(iface)
        db.close()


def check_stuck(con, now):
    if WIFI_STUCK_S <= 0:
        return
    for iface, t0 in list(started.items()):
        if not is_wifi(iface):
            continue
        st, ok_ts = stuck.get(iface), last_ok.get((iface, "gateway"))
        if st is None:
            age = now - (ok_ts or t0)
            if link_ok.get(iface) and age >= WIFI_STUCK_S and wired_reaches_router(now):
                ap, sig = wifi_link(iface)
                start = (ok_ts or t0) + 1
                detail = f"access point {ap}, signal {sig if sig is not None else '?'} dBm"
                cur = con.execute("INSERT INTO events(ts_start,ts_end,kind,iface,detail) "
                                  "VALUES(?,?,?,?,?)", (start, None, "wifi_stuck", iface, detail))
                con.commit()
                stuck[iface] = {"id": cur.lastrowid, "start": start, "resets": 0, "next": now,
                                "last_reset": 0, "detail": detail}
                close = sig is not None and sig > -35
                alerter.send(
                    "Monitor's Wi-Fi stuck, resetting it",
                    f"The monitor's Wi-Fi still shows connected to {ap}"
                    f"{f' ({sig} dBm)' if sig is not None else ''} but has passed no traffic for "
                    f"{fmt_dur(age)}, while its wired connection reaches the router fine. This is "
                    "the monitor, not the customer's network. It will reset its Wi-Fi now and "
                    "retry with longer gaps; that time is left out of the Wi-Fi results."
                    + (f"\nThe signal is very strong ({sig} dBm): the Pi is probably right next to "
                       "the access point. Move it a few feet away, to where calls happen."
                       if close else ""), priority="high", tags="warning")
            continue
        if ok_ts and ok_ts > st["start"]:  # replies over Wi-Fi again
            n = st["resets"]
            how = ("on its own" if not n else
                   f"after {n} reset(s), the last one fixed it" if ok_ts - st["last_reset"] < 300
                   else f"on its own, after {n} reset(s) that didn't fix it")
            con.execute("UPDATE events SET ts_end=? WHERE id=?", (ok_ts, st["id"]))
            con.execute("INSERT INTO events(ts_start,ts_end,kind,iface,detail) VALUES(?,?,?,?,?)",
                        (ok_ts, ok_ts, "wifi_recovered", iface,
                         f"stuck for {fmt_dur(ok_ts - st['start'])} from {fmt_ts(st['start'])}; "
                         f"working again {how}"))
            con.commit()
            stuck_last[iface] = ok_ts
            del stuck[iface]
        elif link_ok.get(iface) and now >= st["next"] and iface not in resetting:
            st["resets"] += 1
            st["last_reset"] = now
            st["next"] = now + RESET_WAITS_S[min(st["resets"], len(RESET_WAITS_S) - 1)]
            resetting.add(iface)
            threading.Thread(target=reset_wifi, args=(iface, st["resets"], st["id"], st["detail"]),
                             daemon=True).start()


open_ev = {}  # (iface, kind) -> (event id, ts_start): outages in progress


def check_wifi_links(now):
    """Every 5 s: is the Wi-Fi associated with an address? On (re)connect it gets a
    fresh grace period, so the time it was off isn't counted as the router being down."""
    for iface in [i for i in started if is_wifi(i)]:
        ready = iface_ready(iface)
        if ready and not link_ok.get(iface):
            for k in [k for k in last_ok if k[0] == iface]:
                del last_ok[k]
            started[iface] = now
        link_ok[iface] = ready


def outage_watcher():
    """Turns reachability into open/closed events and alerts, once a second."""
    con = connect()
    next_link_check = 0
    while True:
        time.sleep(1)
        now = time.time()
        if now >= next_link_check:
            next_link_check = now + 5
            check_wifi_links(now)
        outage_tick(con, now)


def outage_tick(con, now):
    """One pass: open, close and alert on outages as of `now`."""
    check_stuck(con, now)
    for iface, t0 in list(started.items()):
        no_link = is_wifi(iface) and not link_ok.get(iface)
        if now - t0 < 15 and not no_link:  # grace period after start-up
            continue
        gw_age = now - last_ok.get((iface, "gateway"), t0)
        in_age = now - last_ok.get((iface, "internet"), t0)
        gw_down = gw_age > OUTAGE_S and not no_link
        in_down = (in_age > OUTAGE_S) and not gw_down and not no_link
        # IPv6-only outage = router and IPv4 internet answer, IPv6 internet doesn't.
        # Only while the network has IPv6 (grace period after it appears).
        # Counted from when IPv4 was last fine too, so a whole-internet outage that
        # IPv6 recovers from a moment later isn't logged again as an IPv6 outage.
        if gw_down or in_down or no_link:
            v4_bad[iface] = now
        t6 = v6_since.get(iface)
        v6_from = max(last_ok.get((iface, "internet6"), 0), t6 or 0, v4_bad.get(iface, 0))
        v6_down = bool(t6) and now - t6 >= 15 and now - v6_from > OUTAGE_S
        # internet-only outage = gateway answers but no internet target does
        states = {"gateway_down": gw_down, "internet_down": in_down, "ipv6_down": v6_down}
        for kind, down in states.items():
            key = (iface, kind)
            if down and key not in open_ev:
                role = {"gateway_down": "gateway", "internet_down": "internet",
                        "ipv6_down": "internet6"}[kind]
                ts_start = (v6_from if role == "internet6"
                            else last_ok.get((iface, role), t0)) + 1
                cur = con.execute(
                    "INSERT INTO events(ts_start,ts_end,kind,iface,detail) VALUES(?,?,?,?,?)",
                    (ts_start, None, kind, iface, ""))
                con.commit()
                open_ev[key] = (cur.lastrowid, ts_start)
            elif not down and key in open_ev:
                ev_id, ts_start = open_ev.pop(key)
                con.execute("UPDATE events SET ts_end=? WHERE id=?", (now, ev_id))
                con.commit()
                dur = now - ts_start
                # ended because Wi-Fi dropped: the probe's "Wi-Fi disconnected"
                # alert covers it, so don't also blame the router. Same while the
                # monitor's own Wi-Fi was stuck: its own alert covers that.
                ours = is_wifi(iface) and (iface in stuck
                                           or stuck_last.get(iface, 0) >= ts_start)
                if dur >= MIN_ALERT_S and not no_link and not ours:
                    title, body = outage_alert(kind, iface, ts_start, now, db=con)
                    alerter.send(title, body, priority="default" if kind == "ipv6_down"
                                 else "high", tags="rotating_light")


def main():
    signal.signal(signal.SIGTERM, on_stop)
    # close any events left open by a crash or power loss
    con = connect()
    con.execute("UPDATE events SET ts_end=ts_start, detail='monitor restarted during event' "
                "WHERE ts_end IS NULL AND kind IN ('internet_down','gateway_down','ipv6_down',"
                "'wifi_stuck')")
    con.commit()
    threading.Thread(target=flusher, daemon=True).start()
    threading.Thread(target=outage_watcher, daemon=True).start()
    running = set()
    while True:
        for iface in active_interfaces(conf):
            if iface in running:
                continue
            running.add(iface)
            started[iface] = time.time()
            for t in ["gateway"] + INET_TARGETS:
                threading.Thread(target=ping_worker, args=(iface, t), daemon=True).start()
            if not is_wifi(iface):  # IPv6 problems are the router's or ISP's: the cable is enough
                for t in INET6_TARGETS:
                    threading.Thread(target=ping_worker, args=(iface, t, True),
                                     daemon=True).start()
            print(f"monitoring {iface}", file=sys.stderr, flush=True)
        time.sleep(30)  # picks up wlan0 once Wi-Fi is configured


if __name__ == "__main__":
    main()
