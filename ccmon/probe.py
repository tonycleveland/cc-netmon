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
                    fmt_ts, iface_gateway, iface_ipv4, iface_label, load_conf, meta_get,
                    meta_set, probe_setting, run)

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


# ---------------------------------------------------------------- state
def read_state(iface):
    try:
        carrier = open(f"/sys/class/net/{iface}/operstate").read().strip()
    except OSError:
        carrier = "missing"
    ip, _ = iface_ipv4(iface)
    gw = iface_gateway(iface)
    gw_mac = None
    if gw:
        _, out, _ = run(["ip", "neigh", "show", gw, "dev", iface])
        m = re.search(r"lladdr ([0-9a-f:]{17})", out)
        gw_mac = m.group(1) if m else None
    _, out, _ = run(["nmcli", "-g", "IP4.DNS", "device", "show", iface])
    dns = ",".join(sorted(x for x in out.replace("|", "\n").split() if x))
    st = {"link": carrier, "ip": ip, "gw": gw, "gw_mac": gw_mac, "dns": dns}
    if iface.startswith("wl"):
        _, out, _ = run(["iw", "dev", iface, "link"])
        g = lambda rx: (re.search(rx, out) or [None, None])[1]
        st["bssid"] = g(r"Connected to ([0-9a-f:]{17})")
        st["ssid"] = g(r"SSID: (.+)")
        sig, freq, tx = g(r"signal: (-?\d+)"), g(r"freq: ([\d.]+)"), g(r"tx bitrate: ([\d.]+)")
        if st["bssid"]:
            con.execute("INSERT INTO wifi VALUES(?,?,?,?,?,?)",
                        (time.time(), st["ssid"], st["bssid"], float(sig) if sig else None,
                         float(freq) if freq else None, float(tx) if tx else None))
            con.commit()
    return st


prev = {}


def check_state():
    for iface in active_interfaces(conf):
        st = read_state(iface)
        old = prev.get(iface)
        prev[iface] = st
        if old is None:
            continue
        if old["link"] == "up" and st["link"] != "up":
            event("link_down", iface, f"link went {st['link']}", ts_end=0)
        if old["link"] != "up" and st["link"] == "up":
            row = con.execute("SELECT id FROM events WHERE kind='link_down' AND iface=? "
                              "AND ts_end=0 ORDER BY id DESC LIMIT 1", (iface,)).fetchone()
            if row:
                con.execute("UPDATE events SET ts_end=? WHERE id=?", (time.time(), row[0]))
                con.commit()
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
            m = re.search(r"Query time: (\d+) msec", out)
            ok = rc == 0 and m and "status: NOERROR" in out
            ms = float(m.group(1)) if ok else None
            fails += 0 if ok else 1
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
        down = up = png = jit = None
        server = err = None
        if shutil.which("librespeed-cli"):
            rc, out, e = run(["librespeed-cli", "--json", "--source", ip], timeout=180)
            try:
                r = json.loads(out)
                r = r[0] if isinstance(r, list) else r
                down, up = r.get("download"), r.get("upload")
                png, jit = r.get("ping"), r.get("jitter")
                server = (r.get("server") or {}).get("name")
            except (ValueError, IndexError, AttributeError):
                err = (e or out)[:300] or "no output"
        elif shutil.which("speedtest-cli"):
            rc, out, e = run(["speedtest-cli", "--json", "--secure", "--source", ip], timeout=180)
            try:
                r = json.loads(out)
                down, up = r["download"] / 1e6, r["upload"] / 1e6
                png, server = r.get("ping"), (r.get("server") or {}).get("sponsor")
            except (ValueError, KeyError):
                err = (e or out)[:300] or "no output"
        else:
            err = "no speed test tool installed"
        con.execute("INSERT INTO speedtests VALUES(?,?,?,?,?,?,?,?)",
                    (time.time(), iface, down, up, png, jit, server, err))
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
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) < 2 or not re.match(r"\d+\.\d+\.\d+\.\d+$", parts[0]):
            continue
        ip, mac = parts[0], parts[1].lower()
        vendor = parts[2] if len(parts) > 2 else ""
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
    _, out, _ = run(["nmcli", "-t", "-f", "DHCP4", "device", "show", iface])
    opts = dict(re.findall(r"DHCP4\.OPTION\[\d+\]:(\w+) = (.*)", out))
    try:
        return {"expiry": float(opts["expiry"]), "lease_s": float(opts["dhcp_lease_time"]),
                "server": opts.get("dhcp_server_identifier", ""), "ip": opts.get("ip_address", "")}
    except (KeyError, ValueError):
        return None


def check_lease():
    for iface in active_interfaces(conf):
        cur, old = read_lease(iface), lease_prev.get(iface)
        now = time.time()
        if cur is None:
            try:
                up = open(f"/sys/class/net/{iface}/operstate").read().strip() == "up"
            except OSError:
                up = False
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
ARP_REPLY = re.compile(r"reply from [\d.]+ \[([0-9A-Fa-f:]{17})\]\s+([\d.]+)ms")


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
            replies = ARP_REPLY.findall(out)
            macs = sorted({m.lower() for m, _ in replies})
            ms = min(float(t) for _, t in replies) if replies else None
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
    rc, out, err = run(cmd, timeout=30)
    r = json.loads(out or "{}")
    if r.get("error") or rc != 0:
        raise RuntimeError(r.get("error") or err.strip() or "iperf3 failed")
    end = r["end"]
    return end["sum_received"]["bits_per_second"] / 1e6, end.get("sum_sent", {}).get("retransmits")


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
        try:
            up, retr = iperf(ip, src, reverse=False)
            time.sleep(2)
            down, _ = iperf(ip, src, reverse=True)
        except (RuntimeError, ValueError, KeyError) as e:
            err = str(e)[:200]
        con.execute("INSERT INTO backhaul VALUES(?,?,?,?,?,?,?)",
                    (time.time(), peer, ip, up, down, retr, err))
        con.commit()
        if err:
            event("backhaul_fail", "eth0", f"to {peer} ({ip}): {err}")
        return  # one gateway peer is enough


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

    def first_delay(f, every):
        if f is check_state:
            return 5
        if f in heavy:  # random start so two units never test at the same moment
            return random.uniform(120, max(180, every))
        return 60

    next_run = {f: time.time() + first_delay(f, every) for f, every in jobs}
    print("enabled: " + ", ".join(f"{f.__name__}={int(e)}s" for f, e in jobs if e > 0), flush=True)
    while True:
        for f, every in jobs:
            if every <= 0 or time.time() < next_run[f]:
                continue
            try:
                f()
            except Exception as e:  # never let one probe kill the service
                print(f"{f.__name__}: {e}", flush=True)
            spread = random.uniform(0.9, 1.1) if f in heavy else 1.0
            next_run[f] = time.time() + every * spread
        time.sleep(1)


if __name__ == "__main__":
    main()
