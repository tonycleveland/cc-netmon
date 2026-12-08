# Changelog

## 0.3.0 (2026-12-08)

Changes from the two home field tests, plus IPv6, SD card wear, the public release
and a test suite. Highlights:
- The monitor's own speed and backhaul tests, and its own stuck Wi-Fi, no longer
  count against the customer's network; stuck Wi-Fi is detected and reset.
- Heavy tests wait while the network looks busy; cable link speed is checked.
- Lite IPv6 monitoring on the cable, and IPv6 loss on Wi-Fi.
- Fewer SD card writes; the two units reach each other by Tailscale address.
- MIT license, CONTRIBUTING, CI; unit tests, an install test and `ccmon-bench`.

Updating a unit erases its current test data (see README "Updating to a new version").

- `ccmon-bench --wifi-join`: joins the Wi-Fi first (password asked at the start)
  and waits until the monitor logs it, so the Wi-Fi tests run in the same pass.
- Fix: `ccmon-bench` stopped at the first test with an nft syntax error (rules
  were added without a chain). It now stops cleanly if nft refuses a rule, and
  the GitHub check loads every fault rule (`ccmon-bench --check-rules`).
- The bench test and the fixture capture are now installed on every unit as
  `ccmon-bench` and `ccmon-capture` (were `tools/` scripts that had to be copied
  over by hand). Run them with `sudo` over SSH.
- Tests: a pytest suite (`tests/`, ~150 tests, no Pi needed) for every
  command-output reader, the probe's and pinger's event rules, heavy-test timing,
  DHCP packets and the web app; an install test (`install.sh` twice in a Debian
  Trixie container); `ccmon-bench` (`bin/ccmon-bench`), which breaks things on purpose on a
  real Pi and checks the events; and `ccmon-capture` +
  `scrub_capture.py` to add real, scrubbed command output as test data. All but
  the bench test run on every push.
- To make that testable, command running and output reading are now separate
  functions, and `ccmon-wifi`'s password step is `ccmon/wifikey.py`. No change
  in behavior.
- `install.sh`: the sudoers rule is now `etc/sudoers-ccmon`, checked before it
  goes live (a bad file can't lock out sudo); `/etc/hosts` is rewritten in place.
- IPv6 on Wi-Fi: the dashboard's Wi-Fi panel shows its IPv6 range, and a new
  event and alert, "Wi-Fi lost its IPv6 addresses", fire when Wi-Fi loses IPv6
  for about a minute while the cable keeps it (mesh Wi-Fi dropping the
  router's IPv6 announcements). Report: Wi-Fi status in the IPv6 tile and a
  Wi-Fi finding. No IPv6 pings over Wi-Fi. **Needs a check on a Pi.**
- Fix: the two units could fail to reach each other (combined view: "Couldn't
  reach the other unit ... timed out"). The router answered the other unit's
  name with its home-network address, where the firewall blocks the dashboard.
  Peers are now reached by the Tailscale address that Tailscale itself reports.
  **Needs a check on the Pis.**
- `ccmon-wifi` no longer puts the Wi-Fi password on a command line (where any
  process could read it): it writes it into NetworkManager's root-only profile
  file from stdin and reloads it. **Needs a join test on a Pi.**
- `ccmon-status`: fixed the IPv6 line (an apostrophe could break the script).
- GitHub Actions check: `simulate.py --check` and `shellcheck` on every push.
  The simulator now shows only made-up values (unit names, addresses,
  Tailscale IP) rather than the computer it runs on (`CCMON_SIM`).
- README: overview for visitors, screenshots, check badge. DESIGN "Known
  limits" rewritten to show what the home field tests verified on hardware;
  CSRF decision recorded. Findings doc reworded as a field-test write-up.
- MIT `LICENSE` added (the Connected Craftsman name and logo excluded; see
  README "License"). New `CONTRIBUTING.md` (layout, checks and
  project rules) and a short `CLAUDE.md` that imports it for Claude Code. Runbook summary no longer points at a private
  workspace.
- **Less wear on the SD card.** The database no longer forces every save onto
  the card (SQLite `synchronous=NORMAL`, safe with the WAL mode it already
  uses), and the pinger writes pings every 10 s instead of every 2 s. A sudden
  power cut can lose the last few seconds of pings but can't corrupt the
  database; a normal stop or reboot saves them first. README suggests a
  high-endurance card. The write savings need checking on a Pi.
- **IPv6 is now checked (lite).** On the cable, while the network has IPv6, each
  unit pings Cloudflare and Google over IPv6 every second (`targets6` in
  `[ping]`; blank turns it off). New events: **Internet unreachable over IPv6
  (IPv4 still working)**, **Network lost its IPv6 addresses** and **Network's
  IPv6 address range changed**, with alerts for the first two. The report gets
  an IPv6 tile ("In use" / "Not in use"), IPv6 rows in the quality table,
  IPv6 outages in the outage log and plain-language findings; IPv6 outages
  don't lower "% up" and aren't in the whole-home view. The dashboard's Network
  panel and `ccmon-status` show the IPv6 range. Homes without IPv6 record
  nothing extra. About 13 MB/day more data when IPv6 is in use. No new job
  steps. Checked in the simulator only: **IPv6 pinging needs a bench test on a
  Pi** (and a network with IPv6).
- **The monitor's own tests no longer count against the network.** Speed and
  backhaul tests now record their start time. The report leaves pings during
  any test, from either unit, out of its loss, latency and jitter figures, and
  says how much time it left out. Outages inside a test are listed as "not
  counted". The dashboard's latency and loss charts shade test windows orange.
  New `/api/tests` lets the linked unit fetch the windows. Older data uses an
  estimated window (70 s before to 5 s after a test finished). Replaying the
  2026-12-04 home test: gateway loss to 1.1.1.1 0.67% (was 0.77%), to the
  router 0.03% (was 0.13%). The database gains a `ts_start` column on
  `speedtests` and `backhaul`, added automatically on first start.
- **Stuck Wi-Fi is detected and reset.** If the router doesn't answer over Wi-Fi
  for 2 minutes (`wifi_stuck_s`) while the cable reaches it, the pinger logs
  "Monitor's own Wi-Fi stopped passing traffic", sends one **Monitor's Wi-Fi
  stuck** alert, and resets the Wi-Fi (now, then after 2, 5, 15, 30, 60 min,
  then hourly; from the 3rd try it also reloads the driver). Each try and the
  recovery are logged. The Wi-Fi drop the reset causes doesn't send its own
  alert. The report leaves stuck time out of Wi-Fi figures and outage counts
  (and a late address renewal caused by it), adds a note that it was most
  likely the monitor, and mentions placement when the signal was very strong.
  It also finds stuck periods in older data. Replaying the 2026-12-07 export:
  one 10.6 h stall, and Wi-Fi loss 0.03% instead of about 19%. The detection
  is checked against real data. **The reset and driver reload need a bench
  test on a Pi.**
- Slow cable now shows in the report: a note before the findings, and speed and
  backhaul tiles marked "limited by monitor's link" when either unit's cable was
  under 1000 Mb/s or half duplex during the test.
- README: new **Tailscale access policy** section (tag `tag:netmon`, grants and
  legacy acls, SSH rule) and the tagged auth key in the build steps. The
  installer's closing message points to it. `ccmon-status` now shows whether
  the linked unit is reachable.
- `replay_export.py --check` now also checks the 2026-12-07 export pair, and the
  item-2 checks for the 2026-12-04 pair are required. `simulate.py --check` covers
  the slow-cable caveat, an outage inside a speed test, and stuck Wi-Fi.
- Speed and backhaul tests wait while the network looks busy, so the monitor
  doesn't load the network during someone's call. "Busy" = 2 or more lost pings to
  one target, or latency at least double normal (and 15 ms higher), in the last
  minute, from the pings the unit already takes. A postponed test retries after
  10, 20, 40... minutes, and runs anyway once 12 hours have passed since the last
  one (new setting `busy_max_interval_h`, default 12; 0 turns the check off). The
  backhaul test only checks the path to the main router. Postponements are logged
  to the probe's journal (`journalctl -u ccmon-probe`). Tested offline against the
  2026-12-04 home-test data and with a fake clock; needs a check on a Pi.
- Cable link speed: every 10 s the probe records the wired link's speed and duplex.
  The dashboard's Network panel shows it ("1 Gb/s · full duplex"), with a "slow
  cable or port" warning under 1000 Mb/s or at half duplex; the Wi-Fi card shows
  the Wi-Fi rate to the access point. A change logs a `link_speed_change` event,
  and a slow link sends one **Cable connected at only N Mb/s** alert. Also in
  `/api/info` and `ccmon-status`. Found in the 2026-12-04 home test, where a bad
  cable held a unit at 10 Mb/s and capped every speed result unnoticed. The
  simulator now seeds the gateway unit at 10 Mb/s. Reading the link speed from
  `/sys/class/net` and the alert still need checking on a Pi (the simulator fakes it).
- New `tools/replay_export.py`: replays real exports (the dashboard's raw-data zip)
  on a PC, one or both units, with the combined view. `--check` renders every page
  and, for the 2026-12-04 home bench test, checks the diagnosis against what the
  raw data showed; checks for fixes not built yet show as PENDING. Keep exports in
  `.sim/` (git-ignored, they hold real MAC addresses).
- New `/api/report`: the report's numbers as JSON (read-only, same access as the
  dashboard).
- `simulate.py` no longer wipes all of `.sim/`, only its own two folders, so
  exports kept in `.sim/exports/` survive a simulator run.
- README: "Finding the alert topic later" explains how to read the ntfy topic from
  `/etc/ccmon/ccmon.conf` after install, subscribe on a phone, and change it.
- README: what the installer sets (unit name, topic, Tailscale) versus what the
  setup page sets per job, and how to switch between one and two units without
  re-installing. Same rule recorded in CONTRIBUTING.md and docs/DESIGN.md.
- Dashboard works on phones: charts keep a fixed height instead of shrinking to a
  strip, legend moves under the chart in small type, time axis uses evenly spaced
  short labels, and the events table becomes a stacked list. Charts redraw when the
  phone is rotated. Report tables scroll sideways on narrow screens (print unchanged).
- `simulate.py --shots` also saves phone-size (390 px) screenshots (`*-phone.png`).
- README: "Updating to a new version" (build, copy, re-run installer, reboot).
- install.sh: without `--hostname` it now keeps the Pi's current name (the one set in
  Raspberry Pi Imager, or by an earlier install) instead of always renaming it to
  `cc-netmon`, which gave two units the same name. Only the stock `raspberrypi` name
  is replaced (with `cc-netmon-1`). It no longer prints the Tailscale login prompt
  when the Pi is already signed in.
- Docs and examples use the unit names `cc-netmon-1` and `cc-netmon-2`. README gains
  "Renaming a unit" (fix a wrong or duplicate name without losing data).
- `ccmon-report` prints the unit's real name in its `scp` hint.
- Alerts explain themselves: the message body now says what happened, on which
  connection, when, and the likely cause (internet line vs router vs mesh backhaul vs
  Wi-Fi), instead of only a time window. Titles are short ("cc-netmon-1: Internet
  outage, 1m 35s"). Router-change and IP-conflict alerts got plain wording too.
  Tapping an alert opens the unit's dashboard. Alerts are published to ntfy as JSON,
  so any character in a title is safe. README gains "What the alerts mean".
- New address checks (settings `dhcp_interval_min`, `lease_interval_s`, `arp_interval_s`;
  `auto` follows the role):
  - DHCP server check (gateway, every 15 min): one DISCOVER, records every server that
    offers. Events/alerts for two servers, no answer, server changed.
  - Own address lease (both, every 30 s, no traffic): logs renewals; events for a lost
    lease (alert) or an overdue renewal.
  - Router ARP check (both, every 10 s, own thread): events/alert when two devices
    answer for the router. "Lost the main router" alerts and the report now say
    whether the router kept answering ARP (frozen) or not (off / link cut).
  - New tables `dhcp`, `leases`, `arp` (also in the raw-data export, which now
    includes `backhaul` too). Report gains DHCP and lease tiles and findings.
  - Installer adds `iputils-arping`. Simulator seeds the new data and `--check`
    asserts the DHCP and ARP findings.
- `package.sh`: the bundle's `VERSION` file now includes the commit date,
  e.g. `v0.2.0-6-g0fed09f (2026-11-30 10:00)`.
- The running version shows at the bottom of the dashboard and setup page, in
  `ccmon-status`, and in `/api/info`. The installer now keeps the bundle's `VERSION`
  file (`/opt/ccmon/VERSION`); before, it was left in the unpacked folder only.
- Dashboard **Network** panel (new `/api/network`, refreshes every 30 s): per
  connection the unit's IP, router IP / MAC / maker and ARP status, DNS servers,
  address lease (server, length, last and next renewal) and Wi-Fi SSID / AP / band /
  signal; the DHCP servers from the last check and all seen this test; devices
  seen; Tailscale address. All values are HTML-escaped. Simulator seeds a device list
  and `--check` covers `/api/network`.
- Wi-Fi join error handling (`ccmon-wifi`, new `ccmon/wifiscan.py`):
  - Scans first. If the SSID isn't visible it says so, suggests a close match (wrong
    capitals, typo) and lists the networks it can see. Checks password length (8-63),
    open vs secured, WPA3-only (uses SAE), and refuses 802.1X enterprise networks.
  - Explains failures in plain words: wrong password, joined but no DHCP address,
    network vanished, timeout.
  - A failed join now deletes the profile. Before, the leftover profile made the
    monitor log Wi-Fi as if connected and report the router as down.
  - New `--hidden` option and `--` before the SSID.
- Setup page shows Wi-Fi status (none / connected / saved but not connected), a
  "Hidden network" option, and join errors in red. Timeouts and tool errors no
  longer crash the page.
- Pinger: while Wi-Fi isn't connected (no association or no address) it records no
  Wi-Fi pings and raises no router/internet outages; on reconnect it starts a fresh
  grace period. Dashboard shows "Wi-Fi not connected" instead of DOWN.
- Probe: Wi-Fi counts as down when associated without an address; logs "not connected"
  at start; alerts "Wi-Fi not connected" after 5 min and "Wi-Fi dropped / back" on
  reconnect. Open link-down events left over from a restart are now closed.

## 0.2.0 (2026-11-29)
- Roles: `gateway` and `satellite`, set at install (`--role`) or on the setup page.
  Probe intervals default to `auto` and follow the role.
- Backhaul throughput test (iperf3) from satellite to gateway unit; new `backhaul` table
  and `ccmon-iperf` service.
- Combined whole-home view in the report when units are linked with `peers`.
  Satellite findings defer to it.
- Alerts name the unit and role.
- Speed and backhaul tests start at a random time and drift ±10%.
- Repo created with docs/DESIGN.md, tools/simulate.py, tools/package.sh.

## 0.1.0 (2026-11-29)
- First version: 1 s ping logger (wired + optional Wi-Fi), outage events, state/DNS/speed/
  LAN probes, Flask dashboard, branded customer report, raw CSV export, ntfy alerts,
  Tailscale, setup page, reset/wifi/status/report commands.
