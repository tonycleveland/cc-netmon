# Design notes and decision log

## Goal

Leave a small box on a customer's network for a few days. It should need no
router changes and no on-site configuration beyond plugging in Ethernet and
power, be reachable remotely, and produce evidence that says *where* a problem
is: internet line, main router, mesh backhaul, Wi-Fi coverage, or the device.

Requirements as agreed with the owner (2026-11-29):
- Remote access: **Tailscale** (outbound only; no port forwarding).
- Measure: WAN outages and latency, call quality (jitter/loss, DNS, speed),
  LAN events, and a Wi-Fi vantage point.
- Results: live dashboard, real-time alerts, customer-ready branded report,
  raw data export.
- Usage: **one unit reused across customers** (reset between jobs), later
  extended to a **two-unit kit** (gateway + satellite).

## Key reasoning (the "why")

- **Remote access fails exactly during an internet outage.** So everything is
  logged locally first, and outage alerts are sent when the outage *ends*
  (with start time and length). Live visibility during an outage would need
  a cellular modem; considered and not built.
- **One wired unit only sees its own path.** The eero runbook's Track B needs
  two vantage points. Options: the Pi's own Wi-Fi (can't pick which eero node
  it joins), or a second Pi wired to a satellite (tests the backhaul directly).
  Both are supported.
- **A satellite unit's "router unreachable" is a backhaul drop, not a router
  reboot**, unless the gateway unit saw the router drop at the same time.
  That's why roles exist and why the satellite's findings defer to the
  combined view when units are linked.
- **Speed tests can cause the call drops being investigated.** Default every
  2 h, gateway only. Satellite skips internet speed tests (it would measure
  backhaul + WAN together and duplicate the gateway) and runs an iperf3
  backhaul test to the gateway unit instead, which isolates the mesh link.
  Both wait while the network looks busy (backoff up to 12 h; see decision log).
- **LibreSpeed CLI over Ookla.** Ookla's CLI terms target personal,
  non-commercial use; this is a paid service. `speedtest-cli` (apt) is the
  fallback.
- **Raspberry Pi OS Lite + install script, not a custom pi-gen image.** Easier
  to maintain and re-run, and the card can be rebuilt from scratch in 30 min.
  Don't clone a provisioned card to a second Pi: it would share the Tailscale
  identity. Run the installer on each.
- **Install once per Pi; per-job settings live on the setup page.** The
  installer sets only identity: hostname (Tailscale name), ntfy topic,
  Tailscale join. Role and peers are per-job and set by `ccmon-reset` (setup
  page), which restarts the collectors. `ccmon-iperf` is enabled on every unit
  so any unit can be the gateway. Don't move role/peer choices into the
  installer only: switching between one and two units must not need SSH.
- **Outage detection = "seconds since last good reply"** per role target, not
  per-packet counting. A crashed `ping`, a dead link and real loss all look the
  same, which is what we want. Threshold `outage_seconds = 3`, 15 s grace at start.
- **ARP flux.** eth0 and wlan0 are on the same subnet, so replies for the Wi-Fi
  IP can arrive on the cable and corrupt Wi-Fi data. `etc/90-ccmon.conf` sets
  `arp_ignore=1`, `arp_announce=2`, `rp_filter=2`.
- **Wi-Fi power save off** (`wifi.powersave 2`, `iw set power_save off`);
  otherwise it adds fake latency spikes.
- **Dashboard only over Tailscale.** The customer's LAN can't browse it. SSH
  stays open on the LAN (key-only) for on-site recovery.
- **ntfy topics are public by name.** Installer generates a random one; alert
  titles use the unit name, role and job number, not the customer's name.
- **Address checks (DHCP, lease, ARP) are active probes, not capture.** The
  DHCP check sends one DISCOVER (never a REQUEST, so no lease is taken) from
  the Pi's real MAC and reads OFFERs on a raw socket, because NetworkManager
  owns UDP 68. A kernel BPF filter passes only UDP to port 68; the code keeps
  only replies with our random xid and our MAC, and stores just server, MAC,
  offered IP/router/DNS, lease time and answer time. Passive listening to other
  devices' ARP/DHCP was considered and rejected: it is packet capture, which the
  privacy rule and the consent wording exclude. Own-lease watch reads
  `nmcli -f DHCP4` (no traffic). ARP check is `arping -b` to the gateway in its
  own thread so long tests can't pause it; ARP results also tell "router
  frozen" (ARP answers, ping doesn't) from "router off/link cut" (neither).
  DHCP "no answer" only alerts after a server has answered once in the test,
  since some routers may ignore DISCOVERs from a MAC that already has a lease.
- **A saved Wi-Fi profile means "log Wi-Fi"; connected means "count outages".**
  `ccmon-wifi` deletes the profile on any failed join, so a bad password never
  turns into fake router outages. If a saved Wi-Fi later drops (no association
  or no address), the pinger stops recording Wi-Fi pings and raises no
  gateway/internet events; the probe owns it as `link_down` with its own
  alerts. Wired keeps the old behaviour (a dead cable still alerts as router lost).
- **Clock.** Pi 5 has no RTC battery by default; a boot without internet gives
  wrong timestamps until NTP syncs. Recommended: Pi RTC battery (~$5).
- **Consent.** Written customer authorization before leaving the device;
  suggested wording is in README.md.

## Data model (SQLite, `/var/lib/ccmon/ccmon.db`)

| table | contents |
|---|---|
| pings | ts, iface, target (`gateway` / IPv4 / IPv6 address), rtt_ms (NULL = lost). ~40 MB/day with Wi-Fi on, ~13 MB/day more with IPv6 |
| events | id, ts_start, ts_end, kind, iface, detail |
| speedtests | ts (finished), iface, down/up Mbps, ping, jitter, server, error, ts_start (added 2026-12-07; NULL in older data) |
| backhaul | ts (finished), peer, peer_ip, to/from peer Mbps, retransmits, error, ts_start (as above) |
| dns | ts, iface, name, server, ms (NULL = failed) |
| wifi | ts, ssid, bssid, signal_dbm, freq, tx_mbps |
| devices | mac, ip, vendor, first/last seen |
| dhcp | ts, iface, server, server_mac, offered_ip, router, dns, lease_s, ms, error ("no answer"). One row per offering server per check |
| leases | ts, iface, server, ip, lease_s, expiry. First sight of a lease, then one row per renewal |
| arp | ts, iface, target (gateway IP), ms (NULL = no reply), macs (comma list of repliers) |
| meta | test_start, customer, job_id, cached `peer_ip:<peer>`, DHCP state (`dhcp_ever_answered`, `dhcp_last_server`, `dhcp_multi_seen`), `link_speed:<iface>`, `wifi_reset_at` (last time the pinger reset the Wi-Fi), `ipv6:<iface>` (current public IPv6 ranges, blank = none; absent = data from before the IPv6 check), `ipv6_last:<iface>` (last ranges seen) |

Columns added after the first release are listed in `ADDED_COLUMNS` in
`common.py`; `connect()` adds any an older database lacks.

## Two-unit linking

`[general] peers = cc-netmon-2` (Tailscale machine name; reached by its
Tailscale address via `tailscale ip -4`, not DNS). Each unit exposes
`/api/info` and `/api/outages?since=`. The report fetches the peer live at
render time (no copy is stored), clusters overlapping eth0 outages (5 s slack)
from both units, and classifies each incident:

| Gateway unit (A) | Satellite unit (B) | verdict |
|---|---|---|
| gateway_down or link_down | any | main router rebooted/hung |
| internet_down | any outage | internet line (Priority 0) |
| internet_down | clean | internet line, seen at router only |
| clean | gateway_down / link_down | satellite backhaul (Priority 1) |
| clean | internet_down | satellite-only internet loss (unusual) |

The satellite caches the gateway unit's LAN IP so the backhaul test still runs
while Tailscale is down.

## Verified so far, and known limits

**Verified on hardware.** Two Pi 5 units ran two home tests on a Google/Nest
Wifi mesh (2026-11-30 to 12-04, 92.5 h; 12-04 to 12-07, 72 h), gateway unit on
the main router and satellite unit on a mesh point with Wi-Fi on. That exercised
the 1 s pinger on both interfaces, `iw`/`nmcli` state, the LAN scan
(`arp-scan`), LibreSpeed speed tests, `iperf3` backhaul tests, the DHCP server
check, the lease watch, the ARP check, the Wi-Fi join, link-speed recording,
Tailscale access and the two-unit combined view. Both raw exports replay with
`tools/replay_export.py --check` (see `docs/findings-2026-12-04-home-test.md`).

**Not yet verified on hardware** (unit tests, simulator or replay only). Most of
these are now steps in `ccmon-bench` (`bin/ccmon-bench`); run it on a unit to close them:

- Stuck-Wi-Fi recovery (2026-12-07): detection is checked against the 12-07
  export, but the live reset (`nmcli connection down/up`), the driver reload
  (`modprobe -r brcmfmac_wcc brcmfmac`, from the 3rd try) and the probe
  recognising the drop as its own need a bench test: e.g. block the router's
  replies on wlan0 only with `iptables -A INPUT -i wlan0 -s <router> -j DROP`
  for 3 minutes.
- IPv6 monitoring (2026-12-08): `ping -6 -I eth0` on Trixie, NetworkManager
  picking up the router's IPv6 range, and a forced IPv6 outage (e.g.
  `ip6tables -A INPUT -i eth0 -s 2606:4700:4700::1111 -j DROP` for a minute)
  giving one `ipv6_down` and an alert. Wi-Fi IPv6 (`wifi_ipv6_lost`): that
  NetworkManager gives wlan0 the router's IPv6 range, and that a roam between
  mesh nodes doesn't trip it (6 checks, about a minute).
- SD-card write batching (2026-12-08): the actual reduction in writes.
- `ccmon-wifi` saving the password through the profile file (2026-12-08):
  join a WPA2 and a WPA3 network, with a password containing `\` and one
  starting with a space.
- `ccmon-wifi` error wording for wrong password, out of range and DHCP failure.
- eero specifically: both home tests ran on Google/Nest Wifi. eero answering
  the DHCP check and its IPv6 behaviour are still to be seen on a job.
- Re-running `install.sh` on a Pi already tagged in Tailscale (the container
  install test covers the update path with Tailscale stood in).
- Reaching the linked unit by its Tailscale address (`tailscale ip -4 <name>`)
  as the `ccmon` user (2026-12-08).

**Known limits:**

- Combined view needs the peer online at report time.
- Device list double-counts phones using random MAC addresses.
- `configparser` rewrites drop comments in `/etc/ccmon/ccmon.conf` after
  `ccmon-reset` runs.
- The setup page's forms have no CSRF token. Accepted: the dashboard is
  reachable only over Tailscale (`etc/firewall.nft`), from the job owner's own
  devices.
- Test windows recorded before 2026-12-07 have only a finish time; the report
  estimates them as 70 s before to 5 s after it.
- Report thresholds (loss > 1%, jitter > 30 ms) are looser than the runbook's
  Teams targets (< 0.1% loss, < 15 ms jitter per 15 s window). See
  `docs/reference/runbook-summary.md`.
- Logo file still shows an older tagline; swap when an updated logo exists.

## Ideas not built

- Cellular (LTE) backup for live access during outages.
- Storing the peer's data at report time so a combined report survives
  after a unit is collected.
- More than two units / a hub view.
- Auto-generated PDF instead of browser print-to-PDF.

## Decision log

- 2026-11-29: v0.1. Single-unit design (Tailscale, ntfy, Flask + Chart.js,
  SQLite, LibreSpeed, arp-scan, Wi-Fi vantage point, branded report).
- 2026-11-29: v0.2. Roles (gateway/satellite) with role-based test defaults,
  iperf3 backhaul test, combined two-unit report, unit name in alerts,
  randomized heavy-test scheduling.
- 2026-11-29: Moved to git repo `cc-netmon`; added this file and
  the simulation/regression harness.
- 2026-11-30: Alerts rewritten to explain themselves (JSON publish, click to
  dashboard). Added DHCP server check, own-lease watch and gateway ARP check;
  passive ARP/DHCP listening rejected on privacy grounds.
- 2026-12-04: Home bench test (92.5 h, two units) analysed in
  `docs/findings-2026-12-04-home-test.md`. Added `tools/replay_export.py` so real
  exports become a regression test: `CCMON_NOW` freezes the clock at the end of
  the data so the report covers the real window, and `/api/report` gives the
  check numbers instead of HTML to scrape. Checks for fixes not built yet are
  reported as pending rather than failing.
- 2026-12-04: Cable link speed recorded and shown (a 10 Mb/s cable capped every
  speed result in the home test). Heavy tests now wait while the network looks
  busy, judged only from the unit's own pings (no traffic inspection): 2+ lost
  pings to a target in the last minute, or median latency at least 2x and +15 ms
  over the 15 minutes before. Backoff 10, 20, 40... min, never more than
  `busy_max_interval_h` (12 h) between tests, so a bad day still gets speed data.
  The backhaul test checks only the router target: replaying the home test, the
  ISP's loss would otherwise have postponed it for no reason. On that data the
  check fired on about 6% of moments, almost all on the bad-line day. Chosen over
  a fixed longer interval so quiet networks keep full sampling.
- 2026-12-07: The monitor's own tests are kept out of the results (findings
  item 2). Tests now record `ts_start`; the report leaves pings inside any test
  window out of loss, latency and jitter, using **both** units' windows (new
  `/api/tests`, cached 5 min by the asking unit), since the satellite's backhaul
  test runs across the gateway unit's cable and the gateway's speed test fills
  the line both units use. Raw pings are kept, and the charts shade the windows.
  Outages inside a window are listed as "not counted" unless they outlast it.
  Replaying the 2026-12-04 test gives 0.67% loss to 1.1.1.1 (was 0.77%) and
  0.03% to the router (was 0.13%), matching the hand analysis. Test interval
  and iperf3 length were left alone (still an open question).
- 2026-12-07: Stuck Wi-Fi (findings item 13). Rule: no router reply over Wi-Fi
  for `wifi_stuck_s` (120 s) while the cable reaches the router. The cable
  check is what makes it the monitor's fault rather than the customer's: the
  same satellite was serving the cable fine. The pinger logs `wifi_stuck` /
  `wifi_reset` / `wifi_recovered`, alerts once and resets with backoff (0, 2,
  5, 15, 30, 60 min, then hourly; driver reload from try 3). The report applies
  the same rule to the recorded pings as well as using the logged events, so
  older data and replays are handled too. Wording says "most likely the
  monitor", not "certainly": with nothing else measured on that satellite we
  can't rule out its radio.
- 2026-12-07: Slow cable in the report (item 1 finished): a note before the
  findings, and speed/backhaul tiles marked "limited by monitor's link" when
  either unit's cable was under 1000 Mb/s or half duplex at any time in the test
  (live value, or a `link_speed_change` event). The backhaul "dips that low"
  finding is skipped then, since the numbers say nothing about the mesh.
- 2026-12-07: Tailscale access policy documented (item 12). Units are tagged
  `tag:netmon` (tagged auth key, or tag in the admin console); grants for
  admin → units on 80/22 and unit → unit on 80. No installer flag added: a
  tagged auth key does the same with no extra step on the Pi.
- 2026-12-08: SD card wear. The pinger committed every 2 s with SQLite's default
  `synchronous=FULL`, so about 43,000 forced writes a day; volume (~50 MB/day)
  was never the issue, the many small synced writes were. Now
  `synchronous=NORMAL` for every connection (in WAL mode a power cut loses only
  the last commits and can't corrupt the database) and pings are written every
  10 s (`FLUSH_S`), flushed on SIGTERM so a stop or reboot loses nothing. 10 s
  keeps the dashboard's 30 s live status and the busy check (last 60 s) working.
  Not done: read-only root or logs in RAM (data must survive reboots; more setup).
- 2026-12-08: Lite IPv6 monitoring (findings item 15). Why: Comcast and Verizon
  Fios hand out IPv6 and eero supports it, and Teams/Zoom prefer IPv6 when a home
  has it, so IPv6 can break calls while every IPv4 check looks clean. Kept lite:
  cable only (IPv6 faults are the router's or ISP's, so Wi-Fi adds nothing but
  data), two targets (`targets6`: Cloudflare, Google), pinged only while eth0
  has a public IPv6 address, so a home without IPv6 records nothing and shows
  "Not in use". New `ipv6_down` = router and IPv4 internet answer, IPv6
  internet doesn't, timed from when IPv4 was last fine so a whole-internet
  outage isn't logged twice. Listed in the outage log and its own finding, not
  in `OUTAGE_KINDS`: it doesn't lower "% up" and stays out of the combined view.
  The probe tracks the public /64 ranges (not addresses, which rotate for
  privacy): `ipv6_lost` (open until back) after 3 checks in a row without one,
  and `ipv6_prefix_change`. The busy-network check ignores IPv6 targets, so
  broken IPv6 can't postpone speed tests for 12 h.
- 2026-12-08: Peers are reached by their Tailscale address, looked up with
  `tailscale ip -4 <name>`, not by DNS. Seen at home: the satellite's DNS was
  the router only, and the router answers for device hostnames
  (`cc-netmon-1` -> its LAN address), so the satellite's requests went over
  the LAN and the firewall dropped them (port 80 is Tailscale-only). The
  combined view failed one way only. Many customer routers (eero included)
  answer for hostnames too, so MagicDNS can't be relied on. The address is
  kept for 10 min; if Tailscale can't answer, the name is used as before.
- 2026-12-08: IPv6 on Wi-Fi, watched but not pinged. Devices get IPv6 from the
  router's announcements, which go to every device at once; mesh Wi-Fi is
  known to drop those while the cable gets them, so a laptop can lose IPv6
  (and calls on it) while the cable looks fine. The probe now reads wlan0's
  IPv6 range too: the dashboard shows it, and `wifi_ipv6_lost` (open until
  back) is logged when Wi-Fi has had IPv6 and goes 6 checks (~1 min, longer
  than the cable's 3 so a roam doesn't trip it) without it while the cable
  still has it. If the cable lost it too, only the cable's `ipv6_lost` is
  logged. Range changes are logged from the cable only. Not counted while the
  monitor's own Wi-Fi was stuck. Still no IPv6 pings over Wi-Fi: outages are
  the router's or ISP's, which the cable already shows.
- 2026-12-08: Tests in four layers. Until now the only automatic checks were the
  simulator and the export replay, which test the report end to end but never
  the code that runs on the Pi; that code was "verify on hardware". Now:
  (1) a pytest suite (`tests/`, about 1 s, any OS). To make it possible, every
  command's output reader was split from running the command (`parse_*` in
  common.py and probe.py, `parse_ping_line` in pinger.py, `wifikey.py` out of
  `ccmon-wifi`), the pinger's once-a-second work became `outage_tick()`, and the
  heavy-test timing rules became `first_delay`/`next_delay`/`heavy_gate`. Event
  rules are tested by playing short stories with a fake clock. Behavior is
  unchanged: simulator and both replays give the same results.
  (2) simulator + replay, as before. (3) `tools/test_install.sh`: `install.sh`
  twice in a Debian Trixie container, with systemd/Tailscale/Wi-Fi replaced by
  stand-ins, checking that an update keeps hostname, role, peers, topic and the
  Tailscale login. For this, the sudoers rule moved to `etc/sudoers-ccmon` and is
  checked under a name sudo ignores before it goes live, and `/etc/hosts` is
  rewritten in place (Docker mounts it). (4) `ccmon-bench` (`bin/ccmon-bench`) on a real Pi:
  faults made with a temporary nft table that blocks only pings (SSH and
  Tailscale keep working), plus nmcli for the Wi-Fi. Sample command output in
  `tests/fixtures/` is made up in the real formats; `ccmon-capture` +
  `scrub_capture.py` add real, scrubbed output from a Pi.
