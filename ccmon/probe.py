"""Periodic probes: link/IP/gateway/DNS-server state, Wi-Fi, DNS timing,
speed tests, LAN device inventory, DHCP server check, own address lease and
gateway ARP check."""
import json
import random
import re
import shutil
import threading
import time

import dhcp
from common import (Alerter, active_interfaces, connect, csv_list, fetch_peer, fmt_dur,
                    fmt_span, fmt_ts, iface_gateway, iface_ipv4, iface_ipv6, iface_label,
                    iface_link_speed, link_is_slow, load_conf, meta_get, meta_set,
                    network_busy, parse_iw_link, probe_setting, run, sys_net)

conf = load_conf()
P = conf["probe"]
alerter = Alerter(conf)
con = connect()


# Alerts for state changes: (title, plain explanation). Others are logged only.
CHANGE_ALERTS = {
    "gateway_change": ("The network's router changed",
                       "The monitor is now getting its connection from a different router "
                       "address. Someone may have added or swapped a router, or the "
                       "network was reset."),
    "gateway_mac_change": ("Router hardware changed",
                           "The router address stayed the same but a different device is "
                           "answering for it. The router may have been replaced, or two "
                           "devices are acting as the router."),
    "dhcp_server_change": ("Address server changed",
                           "A different device is now handing out network addresses (DHCP). "
                           "A router may have been swapped or reset, or a second router "
                           "took over."),
}


def event(kind, iface, detail, ts_end=None, alert=None, why="", db=None):
    now = time.time()
    db = db or con
    db.execute("INSERT INTO events(ts_start,ts_end,kind,iface,detail) VALUES(?,?,?,?,?)",
               (now, ts_end if ts_end is not None else now, kind, iface, detail))
    db.commit()
    if isinstance(alert, tuple):
        alert, why = alert
    if alert:
        alerter.send(alert, f"{why}\nAt {fmt_ts(now)} on the {iface_label(iface)}. "
                            f"Detail: {detail}".strip())


# ---------------------------------------------------------------- command output
# Readers for what each command prints, kept apart from running it so the tests can
# feed them saved output (tests/fixtures/).
def parse_neigh_mac(out):
    """`ip neigh show <ip> dev X` -> the MAC that answered, or None."""
    m = re.search(r"lladdr ([0-9a-f:]{17})", out)
    return m.group(1) if m else None


def parse_nmcli_dns(out):
    """`nmcli -g IP4.DNS device show X` ("a | b", or one per line) -> "a,b" sorted."""
    return ",".join(sorted(x for x in out.replace("|", "\n").split() if x))


def parse_dig(rc, out):
    """`dig ... +tries=1` -> query time in ms if the lookup worked, else None."""
    m = re.search(r"Query time: (\d+) msec", out)
    return float(m.group(1)) if rc == 0 and m and "status: NOERROR" in out else None


def parse_librespeed(out):
    """`librespeed-cli --json` -> (down, up, ping, jitter, server). Raises ValueError."""
    try:
        r = json.loads(out)
        r = r[0] if isinstance(r, list) else r
        return (r.get("download"), r.get("upload"), r.get("ping"), r.get("jitter"),
                (r.get("server") or {}).get("name"))
    except (IndexError, AttributeError, TypeError) as e:
        raise ValueError(str(e)) from e


def parse_speedtest_cli(out):
    """`speedtest-cli --json` -> (down, up, ping, None, server). Raises ValueError."""
    try:
        r = json.loads(out)
        return (r["download"] / 1e6, r["upload"] / 1e6, r.get("ping"), None,
                (r.get("server") or {}).get("sponsor"))
    except (KeyError, TypeError) as e:
        raise ValueError(str(e)) from e


def parse_arp_scan(out):
    """`arp-scan --plain` -> [(ip, mac lowercase, vendor)]."""
    found = []
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) < 2 or not re.match(r"\d+\.\d+\.\d+\.\d+$", parts[0]):
            continue
        found.append((parts[0], parts[1].lower(), parts[2] if len(parts) > 2 else ""))
    return found


def parse_dhcp4_lease(out):
    """`nmcli -t -f DHCP4 device show X` -> {"expiry", "lease_s", "server", "ip"} or None."""
    opts = dict(re.findall(r"DHCP4\.OPTION\[\d+\]:(\w+) = (.*)", out))
    try:
        return {"expiry": float(opts["expiry"]), "lease_s": float(opts["dhcp_lease_time"]),
                "server": opts.get("dhcp_server_identifier", ""), "ip": opts.get("ip_address", "")}
    except (KeyError, ValueError):
        return None


ARP_REPLY = re.compile(r"reply from [\d.]+ \[([0-9A-Fa-f:]{17})\]\s+([\d.]+)ms")


def parse_arping(out):
    """`arping -c 2 <router>` -> (sorted MACs that answered, fastest reply ms or None)."""
    replies = ARP_REPLY.findall(out)
    macs = sorted({m.lower() for m, _ in replies})
    return macs, (min(float(t) for _, t in replies) if replies else None)


def parse_iperf(rc, out, err):
    """`iperf3 -J` -> (Mbps received, retransmits). Raises RuntimeError on failure."""
    try:
        r = json.loads(out or "{}")
    except ValueError:
        r = {}
    if r.get("error") or rc != 0:
        raise RuntimeError(r.get("error") or err.strip() or "iperf3 failed")
    try:
        end = r["end"]
        return end["sum_received"]["bits_per_second"] / 1e6, end.get("sum_sent", {}).get("retransmits")
    except (KeyError, TypeError) as e:
        raise RuntimeError(f"iperf3 output missing {e}") from e


# ---------------------------------------------------------------- state
def read_state(iface):
    carrier = sys_net(iface, "operstate") or "missing"
    ip, _ = iface_ipv4(iface)
    gw = iface_gateway(iface)
    gw_mac = parse_neigh_mac(run(["ip", "neigh", "show", gw, "dev", iface])[1]) if gw else None
    dns = parse_nmcli_dns(run(["nmcli", "-g", "IP4.DNS", "device", "show", iface])[1])
    st = {"link": carrier, "ip": ip, "gw": gw, "gw_mac": gw_mac, "dns": dns}
    st["ip6"] = ",".join(iface_ipv6(iface))
    if iface.startswith("wl"):
        w = parse_iw_link(run(["iw", "dev", iface, "link"])[1])
        st["bssid"], st["ssid"] = w["bssid"], w["ssid"]
        if st["bssid"]:
            con.execute("INSERT INTO wifi VALUES(?,?,?,?,?,?)",
                        (time.time(), w["ssid"], w["bssid"], w["signal"], w["freq"], w["tx"]))
            con.commit()
    return st


prev = {}


WIFI_DOWN_ALERT_S = 300   # alert once if Wi-Fi stays disconnected this long
MIN_ALERT_S = float(conf["alerts"]["min_outage_seconds"])
wifi_alerted = set()


def connected(iface, st):
    """Wired: link up. Wi-Fi: associated AND has an address (joined but no DHCP = not usable)."""
    return st["link"] == "up" and (bool(st["ip"]) or not iface.startswith("wl"))


def wifi_detail(iface):
    _, ssid, _ = run(["nmcli", "-g", "802-11-wireless.ssid", "connection", "show",
                      conf["general"]["wifi_connection"]])
    _, state, _ = run(["nmcli", "-g", "GENERAL.STATE", "device", "show", iface])
    return ssid.strip(), state.strip()


RESET_DETAIL = "monitor reset its own Wi-Fi"


def reset_by_monitor():
    """Did the pinger just reset the Wi-Fi to unstick it? Then a drop is ours, not news."""
    return time.time() - float(meta_get(con, "wifi_reset_at", 0) or 0) < 120


def link_down_event(iface, why):
    if iface.startswith("wl"):
        ssid, state = wifi_detail(iface)
        why = f"Wi-Fi not connected to '{ssid}' ({state or why})"
        if reset_by_monitor():
            why = f"{RESET_DETAIL} ({why})"
    event("link_down", iface, why, ts_end=0)


last_speed = {}   # iface -> (speed, duplex) last seen while the link was up


def check_link_speed(iface):
    """Record the wired link's negotiated speed; log changes, alert once when it's slow.
    A 10 or 100 Mb/s link (bad cable or port) caps every speed and backhaul result."""
    speed, duplex = iface_link_speed(iface)
    if not speed:
        return  # link down: keep the last speed so a reconnect at a new speed is noticed
    old = last_speed.get(iface)
    last_speed[iface] = (speed, duplex)
    if old == (speed, duplex):
        return
    meta_set(con, f"link_speed:{iface}", f"{speed}/{duplex}")
    text = f"{speed} Mb/s {duplex} duplex"
    if old:
        event("link_speed_change", iface, f"{old[0]} Mb/s {old[1]} duplex -> {text}")
    if link_is_slow(speed, duplex) and (not old or not link_is_slow(*old)):
        alerter.send(f"Cable connected at only {speed} Mb/s",
                     f"The monitor's network cable connected at {text}. Speed and backhaul "
                     "results will be limited by the cable, not the internet service. Try a "
                     "different cable or port.", priority="high")


V6_LOST_CHECKS = 3   # IPv6 missing this many checks in a row (~30 s) = lost, not just slow
V6_LOST_CHECKS_WIFI = 6  # Wi-Fi gets longer: after a reconnect or roam it takes a moment
v6_missing = {}      # iface -> (first check it was missing, checks in a row)


def check_ipv6(iface, st):
    """Watch the network's IPv6 address range. On the cable: logs it going missing
    (ipv6_lost, open until it's back) and changing (ipv6_prefix_change). On Wi-Fi: logs
    it going missing while the cable still has it (wifi_ipv6_lost): the mesh Wi-Fi not
    passing on the router's IPv6 announcements, a Wi-Fi problem, not the ISP's. Range
    changes are logged from the cable only. Stays quiet on networks that never had
    IPv6: that's just "not in use"."""
    now, cur = time.time(), st["ip6"]
    wl = iface.startswith("wl")
    kind = "wifi_ipv6_lost" if wl else "ipv6_lost"
    if meta_get(con, f"ipv6:{iface}") != cur:
        meta_set(con, f"ipv6:{iface}", cur)  # the report's "in use" and current range
    if not connected(iface, st) or not st["ip"]:
        v6_missing.pop(iface, None)
        return  # the cable or IPv4 is down: that's reported elsewhere
    last = meta_get(con, f"ipv6_last:{iface}", "")
    row = con.execute("SELECT id, ts_start FROM events WHERE kind=? AND iface=? AND "
                      "ts_end=0 ORDER BY id DESC LIMIT 1", (kind, iface)).fetchone()
    if not cur:
        if not last or row:
            return
        if wl and not any(meta_get(con, f"ipv6:{i}") for i in active_interfaces(conf)
                          if not i.startswith("wl")):
            v6_missing.pop(iface, None)
            return  # the cable has none either: that's the cable's ipv6_lost, not Wi-Fi's
        first, n = v6_missing.get(iface, (now, 0))
        v6_missing[iface] = (first, n + 1)
        if n + 1 >= (V6_LOST_CHECKS_WIFI if wl else V6_LOST_CHECKS):
            con.execute("INSERT INTO events(ts_start,ts_end,kind,iface,detail) VALUES(?,?,?,?,?)",
                        (first, 0, kind, iface, f"had {last}"))
            con.commit()
            if wl:
                alerter.send("Wi-Fi lost its IPv6 addresses",
                             f"The monitor's Wi-Fi had IPv6 ({last}) and lost it at "
                             f"{fmt_ts(first)}, while the wired connection kept it. Points to the "
                             "mesh Wi-Fi not passing on the router's IPv6 announcements. Devices "
                             "on Wi-Fi fall back to IPv4, and calls that were on IPv6 drop.")
            else:
                alerter.send("Network lost its IPv6 addresses",
                             f"The monitor's wired connection had IPv6 ({last}) and lost it at "
                             f"{fmt_ts(first)}, while IPv4 still works. Teams, Zoom and most "
                             "devices use IPv6 first, so calls that were on it drop. Usually the router "
                             "didn't renew IPv6 from the ISP, often after a modem restart.")
        return
    v6_missing.pop(iface, None)
    if row:
        con.execute("UPDATE events SET ts_end=? WHERE id=?", (now, row[0]))
        con.commit()
    if last and cur != last and not wl:
        event("ipv6_prefix_change", iface, f"{last} -> {cur}")
    if cur != last:
        meta_set(con, f"ipv6_last:{iface}", cur)


def check_state():
    now = time.time()
    for iface in active_interfaces(conf):
        st = read_state(iface)
        if not iface.startswith("wl"):
            check_link_speed(iface)
        check_ipv6(iface, st)
        old = prev.get(iface)
        prev[iface] = st
        wl = iface.startswith("wl")
        if old is None:
            if wl and not connected(iface, st):  # saved Wi-Fi that isn't connected at start
                link_down_event(iface, "not connected when monitoring started")
            continue
        was, now_up = connected(iface, old), connected(iface, st)
        if was and not now_up:
            link_down_event(iface, f"link went {st['link']}" if st["link"] != "up" else "no address")
        row = con.execute("SELECT id, ts_start, detail FROM events WHERE kind='link_down' AND "
                          "iface=? AND ts_end=0 ORDER BY id DESC LIMIT 1", (iface,)).fetchone()
        if row and now_up:
            con.execute("UPDATE events SET ts_end=? WHERE id=?", (now, row[0]))
            con.commit()
            dur = now - row[1]
            ours = (row[2] or "").startswith(RESET_DETAIL)  # the stuck-Wi-Fi alert covers it
            if wl and not ours and (dur >= MIN_ALERT_S or row[0] in wifi_alerted):
                ssid, _ = wifi_detail(iface)
                alerter.send(f"Wi-Fi back after {fmt_dur(dur)}" if row[0] in wifi_alerted
                             else f"Wi-Fi dropped, {fmt_dur(dur)}",
                             f"The monitor's Wi-Fi connection to '{ssid}' was down for "
                             f"{fmt_dur(dur)}.\n{fmt_span(row[1], now)}.\nIf the wired connection "
                             "stayed fine, this points to Wi-Fi coverage or the access point, "
                             "not the internet service.")
            wifi_alerted.discard(row[0])
        elif row and wl and not now_up and row[0] not in wifi_alerted \
                and now - row[1] >= WIFI_DOWN_ALERT_S:
            wifi_alerted.add(row[0])
            ssid, state = wifi_detail(iface)
            alerter.send("Wi-Fi not connected",
                         f"The monitor has been off the Wi-Fi network '{ssid}' for "
                         f"{fmt_dur(now - row[1])} ({state or 'disconnected'}). If the Wi-Fi "
                         "password changed or the Pi is out of range, join again on the setup "
                         "page. The wired connection is still being logged.")
        for key, kind in (("ip", "ip_change"), ("gw", "gateway_change"),
                          ("gw_mac", "gateway_mac_change"), ("dns", "dns_change")):
            if old[key] and st[key] and old[key] != st[key]:
                event(kind, iface, f"{old[key]} -> {st[key]}",
                      alert=CHANGE_ALERTS.get(kind))
        if iface.startswith("wl") and old.get("bssid") and st.get("bssid") \
                and old["bssid"] != st["bssid"]:
            event("wifi_roam", iface, f"{old['bssid']} -> {st['bssid']}")


# ---------------------------------------------------------------- DNS
dns_fail_streak = {}


def check_dns():
    names = csv_list(P["dns_names"])
    for iface in active_interfaces(conf):
        ip, _ = iface_ipv4(iface)
        servers = (prev.get(iface) or {}).get("dns", "").split(",")
        server = servers[0] if servers and servers[0] else None
        if not ip or not server:
            continue
        fails = 0
        for name in names:
            rc, out, _ = run(["dig", "-b", ip, f"@{server}", name, "A",
                              "+tries=1", "+time=2"], timeout=5)
            ms = parse_dig(rc, out)
            fails += 0 if ms is not None else 1
            con.execute("INSERT INTO dns VALUES(?,?,?,?,?)", (time.time(), iface, name, server, ms))
        con.commit()
        streak = dns_fail_streak.get(iface, 0) + 1 if fails == len(names) else 0
        dns_fail_streak[iface] = streak
        if streak == 3:
            event("dns_fail", iface, f"all lookups via {server} failed 3 checks in a row")


# ---------------------------------------------------------------- speed test
def check_speed():
    for iface in active_interfaces(conf):
        ip, _ = iface_ipv4(iface)
        if not ip:
            continue
        t0 = time.time()  # start of the test window (see test_windows in common.py)
        down = up = png = jit = None
        server = err = None
        if shutil.which("librespeed-cli"):
            rc, out, e = run(["librespeed-cli", "--json", "--source", ip], timeout=180)
            try:
                down, up, png, jit, server = parse_librespeed(out)
            except ValueError:
                err = (e or out)[:300] or "no output"
        elif shutil.which("speedtest-cli"):
            rc, out, e = run(["speedtest-cli", "--json", "--secure", "--source", ip], timeout=180)
            try:
                down, up, png, jit, server = parse_speedtest_cli(out)
            except ValueError:
                err = (e or out)[:300] or "no output"
        else:
            err = "no speed test tool installed"
        con.execute("INSERT INTO speedtests(ts,iface,down_mbps,up_mbps,ping_ms,jitter_ms,server,"
                    "error,ts_start) VALUES(?,?,?,?,?,?,?,?,?)",
                    (time.time(), iface, down, up, png, jit, server, err, t0))
        con.commit()
        if err:
            event("speedtest_fail", iface, err[:200])


# ---------------------------------------------------------------- LAN scan
def check_lan():
    iface = "eth0"
    if iface not in active_interfaces(conf) or not iface_ipv4(iface)[0]:
        return
    rc, out, _ = run(["arp-scan", "--interface", iface, "--localnet", "--plain",
                      "--retry=2"], timeout=120)
    now = time.time()
    seen = {}
    baseline = con.execute("SELECT COUNT(*) FROM devices").fetchone()[0] == 0
    for ip, mac, vendor in parse_arp_scan(out):
        seen.setdefault(ip, set()).add(mac)
        row = con.execute("SELECT mac FROM devices WHERE mac=?", (mac,)).fetchone()
        if row:
            con.execute("UPDATE devices SET ip=?, last_seen=? WHERE mac=?", (ip, now, mac))
        else:
            con.execute("INSERT INTO devices VALUES(?,?,?,?,?)", (mac, ip, vendor, now, now))
            if not baseline:
                event("new_device", iface, f"{ip} {mac} {vendor}".strip())
    for ip, macs in seen.items():
        if len(macs) > 1:
            event("ip_conflict", iface, f"{ip} answered by {', '.join(sorted(macs))}",
                  alert="Two devices share one IP address",
                  why=(f"More than one device answered for {ip}. That can cause random "
                       "drops for those devices. Often a device with a fixed IP, or a "
                       "second router handing out addresses."))
    con.commit()


# ---------------------------------------------------------------- DHCP server check
def check_dhcp():
    """Gateway role: ask for an address (DISCOVER only, never REQUEST) and record every
    DHCP server that offers one. Flags two servers, no answer, or a changed server."""
    iface = "eth0"
    if iface not in active_interfaces(conf) or not iface_ipv4(iface)[0]:
        return
    offers = dhcp.discover(iface) or dhcp.discover(iface)  # one retry before calling it silent
    now = time.time()
    if not offers:
        con.execute("INSERT INTO dhcp(ts,iface,error) VALUES(?,?,?)", (now, iface, "no answer"))
        con.commit()
        if meta_get(con, "dhcp_ever_answered"):
            event("dhcp_no_answer", iface, "no DHCP server answered (2 tries)",
                  alert="Address server not answering",
                  why=("Nothing on the network answered a request for a network address "
                       "(DHCP). Devices that connect or reconnect now may not get online."))
        elif not meta_get(con, "dhcp_never_noted"):
            meta_set(con, "dhcp_never_noted", 1)
            event("note", iface, "DHCP check: no server has answered since the test started. "
                                 "This network may not answer DHCP checks; no alerts will be sent "
                                 "for it unless a server answers later.")
        return
    meta_set(con, "dhcp_ever_answered", 1)
    for o in offers:
        con.execute("INSERT INTO dhcp VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (now, iface, o["server"], o["server_mac"], o["offered_ip"], o["router"],
                     o["dns"], o["lease_s"], o["ms"], None))
    con.commit()
    servers = sorted({o["server"] for o in offers})
    desc = "; ".join(f"{o['server']} ({o['server_mac']}) offered {o['offered_ip']}, "
                     f"router {o['router']}" for o in offers)
    if len(servers) > 1:
        if meta_get(con, "dhcp_multi_seen") != ",".join(servers):  # once per set of servers
            meta_set(con, "dhcp_multi_seen", ",".join(servers))
            event("dhcp_multi_server", iface, desc,
                  alert="Two devices are handing out addresses",
                  why=(f"{len(servers)} devices answered a request for a network address "
                       "(DHCP). Devices can end up on the wrong network or behind two "
                       "routers (double NAT), which often drops video calls. Usually one "
                       "of them should be in bridge mode."))
    else:
        last = meta_get(con, "dhcp_last_server")
        if last and last != servers[0]:
            event("dhcp_server_change", iface, f"{last} -> {desc}",
                  alert=CHANGE_ALERTS["dhcp_server_change"])
        meta_set(con, "dhcp_last_server", servers[0])


# ---------------------------------------------------------------- own address lease
lease_prev = {}  # iface -> {"expiry", "lease_s", "server", "ip", "late"}


def read_lease(iface):
    """This unit's current DHCP lease as NetworkManager reports it (no network traffic)."""
    return parse_dhcp4_lease(run(["nmcli", "-t", "-f", "DHCP4", "device", "show", iface])[1])


def check_lease():
    for iface in active_interfaces(conf):
        cur, old = read_lease(iface), lease_prev.get(iface)
        now = time.time()
        if cur is None:
            up = sys_net(iface, "operstate") == "up"
            if old and up:  # had a lease, link still up, lease gone
                event("dhcp_lease_lost", iface,
                      f"lease from {old['server']} for {old['ip']} disappeared",
                      alert="Monitor lost its network address",
                      why=("The monitor's network address (DHCP lease) went away while its "
                           "connection was still up. Other devices may be losing theirs too."))
            if not up or old:
                lease_prev.pop(iface, None)
            continue
        cur["late"] = False
        if old is None or cur["expiry"] > old["expiry"] + 30:  # first sight, or renewed
            con.execute("INSERT INTO leases VALUES(?,?,?,?,?,?)",
                        (now, iface, cur["server"], cur["ip"], cur["lease_s"], cur["expiry"]))
            con.commit()
        else:
            cur["late"] = old["late"]
            # renewal is due at half the lease; allow 10% (at least 2 min) slack
            due = cur["expiry"] - cur["lease_s"] / 2
            if not cur["late"] and now > due + max(120, cur["lease_s"] * 0.1):
                cur["late"] = True
                event("dhcp_renew_late", iface,
                      f"renewal with {cur['server']} overdue by {fmt_dur(now - due)}; "
                      f"lease ends {fmt_ts(cur['expiry'])}")
        lease_prev[iface] = cur


# ---------------------------------------------------------------- gateway ARP check
def arp_loop(every):
    """Own thread so a long speed test or LAN scan can't pause it. Every `every` s,
    asks "who is the router?" (ARP) on each interface and records who answered."""
    if not shutil.which("arping"):
        print("arp check: arping not installed", flush=True)
        return
    db = connect()
    alerted = {}
    time.sleep(20)
    while True:
        t0 = time.time()
        for iface in active_interfaces(conf):
            gw = iface_gateway(iface)
            if not gw or not iface_ipv4(iface)[0]:
                continue
            _, out, _ = run(["arping", "-I", iface, "-b", "-c", "2", "-w", "3", gw], timeout=6)
            macs, ms = parse_arping(out)
            db.execute("INSERT INTO arp VALUES(?,?,?,?,?)",
                       (time.time(), iface, gw, ms, ",".join(macs)))
            db.commit()
            if len(macs) > 1 and alerted.get(iface) != macs:
                alerted[iface] = macs
                event("gateway_arp_conflict", iface, f"{gw} answered by {', '.join(macs)}",
                      alert="Two devices claim to be the router",
                      why=(f"More than one device answered for the router's address ({gw}). "
                           "Traffic can go to the wrong device and drop. Often a second "
                           "router, or a device set to the router's address by mistake."),
                      db=db)
        time.sleep(max(1, every - (time.time() - t0)))


# ---------------------------------------------------------------- backhaul
def peer_lan_ip(peer):
    """Ask the peer unit (over Tailscale) for its wired LAN address; cache it so the
    test still runs when the internet, and therefore Tailscale, is down."""
    try:
        info = fetch_peer(peer, "/api/info")
        if info.get("role") == "gateway" and info.get("eth0_ip"):
            meta_set(con, f"peer_ip:{peer}", info["eth0_ip"])
            return info["eth0_ip"]
        return None
    except Exception:
        return meta_get(con, f"peer_ip:{peer}")


def iperf(ip, src, reverse):
    cmd = ["iperf3", "-c", ip, "-B", src, "-t", "8", "-J"] + (["-R"] if reverse else [])
    return parse_iperf(*run(cmd, timeout=30))


def check_backhaul():
    """Satellite role: measure throughput across the mesh backhaul to the gateway unit."""
    src, _ = iface_ipv4("eth0")
    if not src:
        return
    for peer in csv_list(conf["general"]["peers"]):
        ip = peer_lan_ip(peer)
        if not ip:
            continue
        up = down = retr = None
        err = None
        t0 = time.time()
        try:
            up, retr = iperf(ip, src, reverse=False)
            time.sleep(2)
            down, _ = iperf(ip, src, reverse=True)
        except (RuntimeError, ValueError, KeyError) as e:
            err = str(e)[:200]
        con.execute("INSERT INTO backhaul(ts,peer,peer_ip,to_peer_mbps,from_peer_mbps,"
                    "retransmits,error,ts_start) VALUES(?,?,?,?,?,?,?,?)",
                    (time.time(), peer, ip, up, down, retr, err, t0))
        con.commit()
        if err:
            event("backhaul_fail", "eth0", f"to {peer} ({ip}): {err}")
        return  # one gateway peer is enough


BUSY_RETRY_S = 600  # first wait when the network looks busy; doubles each time
HEAVY = ("check_speed", "check_backhaul")


def first_delay(name, every, rnd=random.uniform):
    """Seconds before a job's first run. Heavy tests start at a random time (2 min up to
    one interval) so two units never test at the same moment."""
    if name == "check_state":
        return 5
    if name in HEAVY:
        return rnd(120, max(180, every))
    return 60


def next_delay(name, every, rnd=random.uniform):
    """Seconds until a job runs again. Heavy tests drift by up to 10% each time, so two
    units that happened to line up drift apart again."""
    return every * (rnd(0.9, 1.1) if name in HEAVY else 1.0)


def heavy_gate(now, every, last_done, max_gap, busy_why, backoff):
    """Should a heavy test run now? Waits while the network looks busy (someone may be
    on a call), backing off 10, 20, 40... min, but never longer than max_gap (or one
    interval, if longer) since the last test. Returns (run now?, wait until, next backoff)."""
    if max_gap <= 0 or not busy_why:
        return True, None, None
    deadline = last_done + max(max_gap, every)
    if now >= deadline:
        return True, None, None
    wait = backoff or BUSY_RETRY_S
    return False, min(now + wait, deadline), wait * 2


def main():
    jobs = [  # (function, interval seconds); 0 = off for this role
        (check_state, float(P["state_interval_s"])),
        (check_dns, probe_setting(conf, "dns_interval_s")),
        (check_lan, probe_setting(conf, "lan_scan_interval_min") * 60),
        (check_speed, probe_setting(conf, "speedtest_interval_min") * 60),
        (check_backhaul, probe_setting(conf, "backhaul_interval_min") * 60),
        (check_dhcp, probe_setting(conf, "dhcp_interval_min") * 60),
        (check_lease, probe_setting(conf, "lease_interval_s")),
    ]
    heavy = (check_speed, check_backhaul)
    arp_every = probe_setting(conf, "arp_interval_s")
    if arp_every > 0:
        threading.Thread(target=arp_loop, args=(arp_every,), daemon=True).start()

    next_run = {f: time.time() + first_delay(f.__name__, every) for f, every in jobs}
    print("enabled: " + ", ".join(f"{f.__name__}={int(e)}s" for f, e in jobs if e > 0), flush=True)
    # Heavy tests wait while the network looks busy (someone may be on a call), backing
    # off 10, 20, 40... min, but never go longer than busy_max_interval_h without a test.
    max_gap = float(P["busy_max_interval_h"]) * 3600
    last_done = {f: time.time() for f in heavy}
    backoff = {}
    while True:
        for f, every in jobs:
            if every <= 0 or time.time() < next_run[f]:
                continue
            if f in heavy and max_gap > 0:
                # the backhaul test stays on the LAN: only the path to the router matters
                why = network_busy(con, targets=["gateway"] if f is check_backhaul else None)
                go, until, nxt = heavy_gate(time.time(), every, last_done[f], max_gap, why,
                                            backoff.get(f))
                if not go:
                    backoff[f], next_run[f] = nxt, until
                    print(f"{f.__name__}: postponed, network looks busy ({why}); next try "
                          f"in {fmt_dur(next_run[f] - time.time())}", flush=True)
                    continue
                if why:
                    print(f"{f.__name__}: network still busy ({why}), running anyway: "
                          f"{fmt_dur(time.time() - last_done[f])} since the last test", flush=True)
                backoff.pop(f, None)
            try:
                f()
            except Exception as e:  # never let one probe kill the service
                print(f"{f.__name__}: {e}", flush=True)
            if f in heavy:
                last_done[f] = time.time()
            next_run[f] = time.time() + next_delay(f.__name__, every)
        time.sleep(1)


if __name__ == "__main__":
    main()
