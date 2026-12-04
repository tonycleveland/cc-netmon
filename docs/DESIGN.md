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
| pings | ts, iface, target (`gateway` / IP), rtt_ms (NULL = lost). ~40 MB/day with Wi-Fi on |
| events | id, ts_start, ts_end, kind, iface, detail |
| speedtests | ts, iface, down/up Mbps, ping, jitter, server, error |
| backhaul | ts, peer, peer_ip, to/from peer Mbps, retransmits, error |
| dns | ts, iface, name, server, ms (NULL = failed) |
| wifi | ts, ssid, bssid, signal_dbm, freq, tx_mbps |
| devices | mac, ip, vendor, first/last seen |
| dhcp | ts, iface, server, server_mac, offered_ip, router, dns, lease_s, ms, error ("no answer"). One row per offering server per check |
| leases | ts, iface, server, ip, lease_s, expiry. First sight of a lease, then one row per renewal |
| arp | ts, iface, target (gateway IP), ms (NULL = no reply), macs (comma list of repliers) |
| meta | test_start, customer, job_id, cached `peer_ip:<peer>`, DHCP state (`dhcp_ever_answered`, `dhcp_last_server`, `dhcp_multi_seen`) |

## Two-unit linking

`[general] peers = cc-netmon-2` (Tailscale MagicDNS name). Each unit exposes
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

## Known limits / not verified

- Only tested against simulated data (`tools/simulate.py`). Not yet run on
  real Pi hardware as of 2026-11-29: ping/iw/nmcli/arp-scan/iperf3/LibreSpeed
  parsing, Tailscale and the firewall still need a bench test (unplug the
  cable a few times; check backhaul figures appear on a satellite unit).
- DHCP check, lease watch and ARP check (added 2026-11-30) are tested only
  offline: packet build/parse, the BPF filter (in an interpreter), and
  `nmcli`/`arping` parsing against expected output. Bench test needed: that
  eero answers the DISCOVER, that NetworkManager's `expiry` option moves on
  renewal, and `arping` output on Trixie.
- Wi-Fi join and disconnect handling (2026-11-30) is tested offline only: the
  scan helper against sample `nmcli` output, and the pinger's link gating with a
  faked link state. The `nmcli` error strings matched in `ccmon-wifi` need
  checking on the bench (wrong password, out of range, DHCP failure).
- `ccmon-wifi` passes the Wi-Fi password to `nmcli` as an argument, so it is
  briefly visible in the process list (pre-existing; against the stdin rule).
- Combined view needs the peer online at report time.
- Device list double-counts phones using random MAC addresses.
- `configparser` rewrites drop comments in `/etc/ccmon/ccmon.conf` after
  `ccmon-reset` runs.
- Logo file (`logohorizontaltransparent.png`) still shows the deprecated
  tagline "Home Technology Services"; swap when an updated logo exists.

- Report thresholds (loss > 1%, jitter > 30 ms) are looser than the runbook's
  Teams targets (< 0.1% loss, < 15 ms jitter per 15 s window). See
  `docs/reference/runbook-summary.md`.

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
