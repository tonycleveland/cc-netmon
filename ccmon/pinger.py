"""1-second ping logger per interface (gateway + internet targets) with outage events.

One `ping` process per (interface, target). Outage state is derived from
"seconds since last good reply", so a crashed ping, a dead link and lost
packets all count the same way.
"""
import re
import subprocess
import sys
import threading
import time

from common import (Alerter, active_interfaces, arp_state, connect, csv_list, fmt_dur,
                    fmt_span, iface_gateway, iface_label, iface_ready, load_conf, role)

REPLY = re.compile(r"^\[(\d+\.\d+)\].*icmp_seq=(\d+).*time=([\d.]+) ms")
NOANSWER = re.compile(r"^\[(\d+\.\d+)\] no answer yet for icmp_seq=(\d+)")

conf = load_conf()
OUTAGE_S = float(conf["ping"]["outage_seconds"])
MIN_ALERT_S = float(conf["alerts"]["min_outage_seconds"])
INET_TARGETS = csv_list(conf["ping"]["targets"])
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
last_ok = {}          # (iface, role) -> ts of last good reply; role = "gateway" | "internet"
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


def ping_worker(iface, target_name):
    """target_name is an IP or the literal 'gateway' (resolved each restart)."""
    role = "gateway" if target_name == "gateway" else "internet"
    while True:
        target = iface_gateway(iface) if role == "gateway" else target_name
        if not target:
            record(time.time(), iface, "gateway", None, role)
            time.sleep(1)
            continue
        label = "gateway" if role == "gateway" else target
        proc = subprocess.Popen(
            ["ping", "-n", "-D", "-O", "-i", "1", "-W", "1", "-I", iface, target],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
        t_restart = time.time() + 300 if role == "gateway" else None
        for line in proc.stdout:
            m = REPLY.match(line)
            if m:
                record(float(m.group(1)), iface, label, float(m.group(3)), role)
            else:
                m = NOANSWER.match(line)
                if m:
                    record(float(m.group(1)), iface, label, None, role)
                elif "unreachable" in line.lower():
                    record(time.time(), iface, label, None, role)
            # re-check the gateway IP every 5 minutes (DHCP may hand out a new one)
            if t_restart and time.time() > t_restart:
                if iface_gateway(iface) != target:
                    proc.kill()
                    break
                t_restart = time.time() + 300
        proc.wait()
        record(time.time(), iface, label, None, role)
        time.sleep(1)


def flusher():
    con = connect()
    while True:
        time.sleep(2)
        with buf_lock:
            rows = buf[:]
            buf.clear()
        if rows:
            con.executemany("INSERT INTO pings VALUES(?,?,?,?)", rows)
            con.commit()


def outage_watcher():
    """Turns reachability into open/closed events and alerts."""
    con = connect()
    open_ev = {}  # (iface, kind) -> (event id, ts_start)
    next_link_check = 0
    while True:
        time.sleep(1)
        now = time.time()
        if now >= next_link_check:
            next_link_check = now + 5
            for iface in [i for i in started if is_wifi(i)]:
                ready = iface_ready(iface)
                if ready and not link_ok.get(iface):  # (re)connected: fresh grace period
                    for k in [k for k in last_ok if k[0] == iface]:
                        del last_ok[k]
                    started[iface] = now
                link_ok[iface] = ready
        for iface, t0 in list(started.items()):
            no_link = is_wifi(iface) and not link_ok.get(iface)
            if now - t0 < 15 and not no_link:  # grace period after start-up
                continue
            gw_age = now - last_ok.get((iface, "gateway"), t0)
            in_age = now - last_ok.get((iface, "internet"), t0)
            gw_down = gw_age > OUTAGE_S and not no_link
            # internet-only outage = gateway answers but no internet target does
            states = {"gateway_down": gw_down,
                      "internet_down": (in_age > OUTAGE_S) and not gw_down and not no_link}
            for kind, down in states.items():
                key = (iface, kind)
                if down and key not in open_ev:
                    role = "gateway" if kind == "gateway_down" else "internet"
                    ts_start = last_ok.get((iface, role), t0) + 1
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
                    # alert covers it, so don't also blame the router
                    if dur >= MIN_ALERT_S and not no_link:
                        title, body = outage_alert(kind, iface, ts_start, now, db=con)
                        alerter.send(title, body, priority="high", tags="rotating_light")


def main():
    # close any events left open by a crash or power loss
    con = connect()
    con.execute("UPDATE events SET ts_end=ts_start, detail='monitor restarted during event' "
                "WHERE ts_end IS NULL AND kind IN ('internet_down','gateway_down')")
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
            print(f"monitoring {iface}", file=sys.stderr, flush=True)
        time.sleep(30)  # picks up wlan0 once Wi-Fi is configured


if __name__ == "__main__":
    main()
