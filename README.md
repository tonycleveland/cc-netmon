# Connected Craftsman Network Monitor (ccmon)

[![check](https://github.com/tonycleveland/cc-netmon/actions/workflows/check.yml/badge.svg)](https://github.com/tonycleveland/cc-netmon/actions/workflows/check.yml)

A leave-behind Raspberry Pi 5 that logs a customer's network for a few days.
Plug in Ethernet and power. It records outages, latency, jitter, packet loss,
DNS, speed, Wi-Fi and LAN changes, sends phone alerts, and produces a branded
report you can hand the customer or their ISP. You reach it from anywhere
over Tailscale. No router changes needed.

## Why it exists

"The Wi-Fi keeps dropping" and "my Teams calls freeze" are hard to fix from a
single visit: the problem is rarely happening while you're there, and the
router's own logs seldom say whether the internet line, the router, the mesh
link or the Wi-Fi was at fault. This monitor stays behind for a few days,
measures every second, and turns what it saw into a plain-language report that
points at the cause.

**What's worth a look in the code:**

- **Two units, one diagnosis.** One unit sits at the main router and one at a
  mesh point. Lining up their outages second by second separates an internet
  line problem (both lose the internet), a router reboot (both lose the router)
  and a mesh backhaul drop (only the satellite does). See `combine()` in
  `ccmon/web.py` and the table in `docs/DESIGN.md`.
- **The monitor doesn't blame the network for its own doing.** Its speed tests
  wait while the network looks busy, and their time windows (from both units)
  are left out of the figures. A stuck Wi-Fi radio on the Pi is detected, reset
  and counted as monitor downtime, not a customer outage.
- **Tested at four levels.** On every push: unit tests for every command-output
  reader and event rule (`tests/`), a simulated two-unit job, and a full install
  (twice) in a Debian container. Two multi-day field runs on real hardware are
  replayed by `tools/replay_export.py` against known results, and
  `ccmon-bench` (`bin/ccmon-bench`) breaks things on purpose on a real Pi before a release.
  The field test write-up is in `docs/findings-2026-12-04-home-test.md`.
- **Metadata only.** Timing, outages, address checks and a device list. It never
  captures traffic contents, and the dashboard is reachable only over Tailscale.

| Dashboard | Customer report (two-unit view) |
|---|---|
| ![Dashboard](docs/screenshots/dashboard.png) | ![Report](docs/screenshots/report.png) |

Screenshots use the simulator's made-up data. Design reasoning and the decision
log are in `docs/DESIGN.md`; layout, checks and project rules in `CONTRIBUTING.md`.

## What it measures

| Every | What |
|---|---|
| 1 s | Ping gateway, 1.1.1.1, 8.8.8.8 on the cable (eth0), and on Wi-Fi (wlan0) once Wi-Fi is set up |
| 1 s | IPv6: ping Cloudflare and Google over IPv6 on the cable, only while the network has IPv6 (`targets6`; blank = off) |
| 10 s | Link up/down, cable link speed (should be 1 Gb/s), IP, gateway IP and MAC, DNS servers, IPv6 address range, Wi-Fi access point and signal |
| 10 s | Router ARP check: who answers for the router's address (catches two devices claiming it, and tells "router frozen" from "router off") |
| 30 s | The monitor's own address lease (DHCP): renewals, overdue renewals, lost address. Reads it from the Pi; no network traffic |
| 60 s | DNS lookup time (microsoft.com, google.com) |
| 10 min | LAN device scan: new devices, two devices on one IP |
| 15 min | DHCP server check: asks for an address (never takes one) and records every server that answers. Catches two DHCP servers, none answering, or the server changing |
| 2 h | Speed test (LibreSpeed). Set `speedtest_interval_min = 0` to turn off |

Speed and backhaul tests fill the connection for a few seconds, so they wait if
the network looks busy (lost pings, or latency well above normal, in the last
minute): someone may be on a call. They try again after 10 min, then 20, 40 and
so on, but never go more than 12 hours without a test
(`busy_max_interval_h`; 0 = always test on schedule). The backhaul test only
looks at the path to the main router, since it never uses the internet line.

The monitor's own tests are kept out of the results. Each speed and backhaul
test records when it started and finished. The report leaves pings from those
windows out of its loss, latency and jitter figures, and it uses the windows of
**both** units, because the satellite's backhaul test also runs across the
gateway unit's cable. An outage inside a test window is still listed, marked
"not counted", unless it lasted longer than the test. The dashboard charts
shade the test windows in orange.

**Stuck Wi-Fi.** Sometimes the Pi's Wi-Fi looks connected but passes no
traffic. If the router doesn't answer over Wi-Fi for 2 minutes
(`wifi_stuck_s`, 0 = off) while the cable reaches it fine, that's the
monitor's fault, not the customer's. The unit logs it, sends one alert and
resets its Wi-Fi: right away, then after 2, 5, 15, 30 and 60 minutes, then
hourly. From the third try it also reloads the Wi-Fi driver. The report
leaves that time out of the Wi-Fi figures and says so. In the 2026-12-04 home
test this happened with the Pi about a foot from the access point
(-14 dBm), so place it a few feet away.

Outages are classified the same way as Track B of the eero call-drop runbook:
"internet down, gateway up" (ISP/modem) versus "gateway down" (router) versus
"Wi-Fi down while wired was fine" (coverage/backhaul).

## Roles: one unit or two

Each unit has a **role**, set on the setup page (or `--role` in the installer):

| Test | Gateway (wired to the main router) | Satellite (wired to a mesh satellite) |
|---|---|---|
| 1-second pings to router + internet | Yes | Yes. Losing the router from here = backhaul drop |
| IPv6 pings and address range (cable) | Yes | Yes |
| IPv6 address range on Wi-Fi (no pings) | If Wi-Fi is on | If Wi-Fi is on |
| Wi-Fi vantage point | Optional | Optional |
| Link, IP, gateway, Wi-Fi state | Yes | Yes |
| Internet speed test | Every 2 h | Off. It would run across the backhaul and just duplicate the gateway unit's result |
| DNS timing | Every 60 s | Off (same DNS server, same path) |
| LAN device scan | Every 10 min | Off (same network; it would double the scan traffic) |
| Backhaul throughput (iperf3 to the gateway unit) | Acts as the target | Every 60 min |
| DHCP server check | Every 15 min | Off (same network, same DHCP servers) |
| Own address lease | Every 30 s | Every 30 s |
| Router ARP check | Every 10 s | Every 10 s. Shows whether the router stayed reachable across the mesh |

Every "auto" value in `/etc/ccmon/ccmon.conf` follows the role. Put a number
there to override, or 0 to turn a test off. Speed and backhaul tests start
at a random time and drift ±10%, so two units never test at the same moment.

**Two-unit kit:** name the Pis `cc-netmon-1` and `cc-netmon-2`, then install
one with `--role gateway --peers cc-netmon-2` and the other with
`--role satellite --peers cc-netmon-1`,
with the same `--ntfy-topic` on both. Alerts say which unit sent them.
Either unit's report then opens with a **whole-home view**: it pulls the
other unit's outages over Tailscale and sorts each incident the same way as
the runbook's Logger A / Logger B table (internet line, main router, or
satellite backhaul). The satellite unit's own findings defer to that view,
so a router reboot isn't blamed on the backhaul. Reset both units at the
start of the job so their test windows match.

**Install once, then use the setup page.** The installer is a one-time step
for each Pi. Switching between one and two units, or swapping which unit is
the gateway, is done from the setup page on each job (see *Each job*).
Only these come from the installer:

| Set by the installer only | Why it matters for two units |
|---|---|
| Unit name (Raspberry Pi Imager, or `--hostname`) | Each Pi needs its own name: `cc-netmon-1` and `cc-netmon-2`. It's the name you type in "Other unit on this job". |
| ntfy alert topic (`--ntfy-topic`) | Use the same topic on both so one phone subscription covers both. You can fix a mismatch later by editing the settings file (see *Finding the alert topic later*). |
| Tailscale sign-in | The units find each other over Tailscale. |

If two Pis end up with the same name, the two-unit view can't tell them
apart. See *Renaming a unit* to fix it without losing data. Every unit can
act as the backhaul-test target, so either Pi can be the gateway on any job.

## One-time build (about 30 minutes)

You need: Pi 5 + case + power supply, the 64 GB card, a computer with an SD
reader, an Ethernet cable into your own router, and a free Tailscale account.
A "high endurance" card (SanDisk High Endurance, Samsung PRO Endurance) is worth
the few extra dollars: the monitor writes all day, every day it's out on a job.

1. **Tailscale.** Sign up at tailscale.com and install it on your phone and
   laptop. Set up the access policy once (see *Tailscale access policy*
   below). Then go to Admin console → Settings → Keys → *Generate auth key*
   (one-off, not reusable), and under *Tags* pick `tag:netmon`. Copy the
   `tskey-auth-...` value. A tagged key tags the Pi as it joins.
2. **Flash the card.** Install Raspberry Pi Imager. Choose *Raspberry Pi 5* →
   *Raspberry Pi OS (other)* → *Raspberry Pi OS Lite (64-bit)* → your card.
   In the customisation screens set:
   - hostname `cc-netmon-1` (the second unit of a kit: `cc-netmon-2`). The
     installer keeps this name.
   - a username and strong password
   - time zone `America/New_York`, keyboard `us`
   - **skip Wi-Fi** (it will run on Ethernet)
   - enable SSH, *public-key authentication only*, paste your laptop's public key
3. **First boot on your own network.** Put the card in, plug Ethernet into
   your router, power on, wait two minutes.
   `ssh <user>@cc-netmon-1.local`
4. **Copy and run the installer** (from your laptop):
   ```
   scp ccmon-netmon.tar.gz <user>@cc-netmon-1.local:
   ssh <user>@cc-netmon-1.local
   tar xzf ccmon-netmon.tar.gz && cd ccmon
   sudo ./install.sh --tailscale-key tskey-auth-XXXX
   ```
   For a two-unit kit add `--role` and `--peers` (see Roles), and on the
   second unit add `--ntfy-topic` with the first unit's topic.
   At the end it prints your **ntfy alert topic**. Install the ntfy app on your
   phone and subscribe to it (see *Finding the alert topic later* if you
   missed it).
5. **Tailscale admin console → Machines → cc-netmon-1.** Check that it shows
   the `tag:netmon` tag and "Expiry disabled". Tailscale turns key expiry off
   for tagged machines. If the Pi isn't tagged, use the machine's **...**
   menu → *Edit ACL tags* to add `tag:netmon`, or choose *Disable key expiry*.
   Do the same for cc-netmon-2. Without either, remote access quietly stops
   after about 180 days.
6. `sudo reboot`. Then from your phone or laptop (Tailscale on) open
   `http://cc-netmon-1/` (or `http://cc-netmon-2/`). You should see live
   status within a minute.
7. **Back up the finished card** (optional): shut down, then make an image of
   the card (Win32 Disk Imager on Windows, `dd` on Mac). Restore it only to
   this same Pi. For a second unit, run the installer fresh so it gets its
   own Tailscale identity. A cloned card would show up as the same machine.

### Tailscale access policy

Do this once per Tailscale account, before the first install. Without it,
Tailscale SSH says "tailnet policy does not permit you to SSH to this node",
dashboards on tagged units don't load, and the two units can't reach each
other.

In the admin console, open **Access controls** and add the following to the
policy file. If it already has a `grants` section, add these entries to it
(newer accounts use grants):

```json
"tagOwners": { "tag:netmon": ["autogroup:admin"] },
"grants": [
  { "src": ["autogroup:admin"], "dst": ["tag:netmon"], "ip": ["tcp:80", "tcp:22"] },
  { "src": ["tag:netmon"],      "dst": ["tag:netmon"], "ip": ["tcp:80"] }
],
"ssh": [
  { "action": "check", "src": ["autogroup:admin"], "dst": ["tag:netmon"],
    "users": ["<pi-username>", "root"] }
]
```

Older accounts have an `acls` section instead. In that case, use these
entries in place of the `grants` entries:

```json
"acls": [
  { "action": "accept", "src": ["autogroup:admin"], "dst": ["tag:netmon:80,22"] },
  { "action": "accept", "src": ["tag:netmon"],      "dst": ["tag:netmon:80"] }
],
```

Replace `<pi-username>` with the username you set in Raspberry Pi Imager.

- **The second rule (unit to unit) is required for two-unit kits.** Without
  it the combined report and the satellite's backhaul test fail quietly.
  `ccmon-status` shows whether a unit can reach its linked unit.
- Tagged machines belong to the tag, not to you. Tailscale's default rules
  cover only your own untagged devices, which is why these rules are needed.
- To tag a Pi that's already installed, use admin console → Machines → the
  Pi → **...** → *Edit ACL tags*. Nothing needs to change on the Pi.
- `"action": "check"` asks you to sign in to Tailscale again now and then
  before SSH. Use `"accept"` if that gets in the way.

### Finding the alert topic later

If the installer's closing message scrolled away, or you're setting up a new
phone, read the topic from the Pi's settings file (over `ssh cc-netmon-1`, or `cc-netmon-2`):

```
grep ntfy_topic /etc/ccmon/ccmon.conf
```

It prints something like `ntfy_topic = cc-netmon-ab12cd34ef`. The part after
`=` is the topic. Then on your phone:

1. Install **ntfy** (App Store or Google Play).
2. Tap **+** (Subscribe to topic), type the topic exactly, leave the server
   as `ntfy.sh`, and tap **Subscribe**.

To check alerts from a laptop instead, open `https://ntfy.sh/<topic>` in a
browser. On a two-unit kit both units use the same topic, so one subscription
covers both. Re-running `install.sh` keeps the existing topic.

To change the topic, edit that line in `/etc/ccmon/ccmon.conf` with
`sudo nano`, then run `sudo systemctl restart ccmon-pinger ccmon-probe` and
subscribe to the new name. On a two-unit kit, change it on both.

### What the alerts mean

Every alert starts with the unit's name and says what happened, when, and
the likely cause. Tap it to open that unit's dashboard (Tailscale on).
Outage alerts arrive when the outage **ends**, because during an internet
outage the Pi can't send anything.

| Alert | What it means |
|---|---|
| **Internet outage** | The router answered but the internet didn't. Likely the internet line, modem or ISP. |
| **Lost the main router** (router unit, wired) | The router itself rebooted, froze or lost power. |
| **Lost the main router** (satellite unit, wired) | The mesh link between that satellite and the main router dropped. If the router unit sent the same alert at the same time, the router went down instead. |
| **Lost the main router** (Wi-Fi) | Wi-Fi was connected but the router stopped answering over it. Wi-Fi coverage or access-point problem, if the wired connection stayed fine. |
| **Wi-Fi dropped** / **Wi-Fi back** | The unit's Wi-Fi connection itself went away (and came back), with how long. Coverage or access point, not the internet. |
| **Wi-Fi not connected** | Saved Wi-Fi has been disconnected for 5 minutes. If the password changed or the Pi is out of range, join again on the setup page. |
| … "still answered basic network checks (ARP)" | Added to any "Lost the main router" alert when the router kept answering ARP: it was on and connected but frozen or overloaded. |
| **The network's router changed** / **Router hardware changed** | A router was added, swapped or reset, or two devices are acting as the router. |
| **Two devices share one IP address** | Can cause random drops for those devices. Often a fixed-IP device or a second router. |
| **Two devices are handing out addresses** | Two DHCP servers, e.g. the ISP router and the eero both acting as routers. Causes double NAT and devices on the wrong network. Put one in bridge mode. |
| **Address server not answering** | Nothing answered the DHCP check. Devices that reconnect now may not get online. Only sent if a server answered earlier in the test. |
| **Address server changed** | A different device is now handing out addresses: a router was swapped or reset, or a second one took over. |
| **Monitor lost its network address** | The Pi's DHCP lease went away while still connected. Other devices are likely affected too. |
| **Two devices claim to be the router** | More than one device answered ARP for the router's address. |
| **Monitor's Wi-Fi stuck, resetting it** | The Pi's own Wi-Fi shows connected but passes no traffic while its cable works. The monitor's fault, not the customer's. It resets itself; that time is left out of the report. If it says the signal is very strong, move the Pi a few feet from the access point. |
| **Internet over IPv6 down** | The internet stopped answering over IPv6 while IPv4 kept working. Calls (Teams, Zoom) use IPv6 first, so they can drop while web pages load. Router IPv6 settings or the ISP's IPv6 service. |
| **Network lost its IPv6 addresses** | The network had IPv6 and it went away for 30 s or more while IPv4 worked. Usually the router not renewing IPv6 from the ISP, often after a modem restart. |
| **Wi-Fi lost its IPv6 addresses** | The monitor's Wi-Fi lost IPv6 for a minute or more while the cable kept it. Points to the mesh Wi-Fi not passing on the router's IPv6 announcements, so devices on Wi-Fi fall back to IPv4 and calls on IPv6 drop. |
| **Cable connected at only 10 (or 100) Mb/s** | The monitor's own cable or the port it's in is faulty or old. Speed and backhaul results are capped by it, not by the internet. Swap the cable or port; the dashboard's Network panel shows the speed. |

Outages shorter than `min_outage_seconds` (10 s by default) are logged but
don't send an alert.

## Updating to a new version

Do this **between jobs**. The installer starts a fresh test, so anything
recorded on the unit is erased. Save the report and raw data first if you
still need them.

1. **Build the bundle** on your laptop, in the cc-netmon folder (on Windows
   use Git Bash):
   ```
   git pull
   bash tools/package.sh
   ```
   This makes `dist/ccmon-netmon.tar.gz`.
2. **Copy it to the Pi and install** (Tailscale on, so this works from
   anywhere; this example is `cc-netmon-1`, repeat for `cc-netmon-2`):
   ```
   scp dist/ccmon-netmon.tar.gz <user>@cc-netmon-1:
   ssh <user>@cc-netmon-1
   rm -rf ccmon && tar xzf ccmon-netmon.tar.gz && cd ccmon
   sudo ./install.sh
   ```
   No options are needed. It keeps the unit's name, role, linked unit, ntfy
   alert topic and Tailscale login, and your settings in
   `/etc/ccmon/ccmon.conf`. It also installs OS updates, so it can take a few
   minutes. Removing the old `ccmon` folder first stops leftover files from
   an older version getting mixed in.
3. `sudo reboot`, then open `http://cc-netmon-1/` and check that live status
   comes back within a minute.
4. **Two-unit kit:** update both units the same way, so they run the same
   version.

Each job then starts as usual with **Erase & start new test** on the setup
page. The update also forgets the customer's saved Wi-Fi, so join it again
on site if you use Wi-Fi.

To see which version a unit is running, look at the bottom of its dashboard
or setup page ("Running version …"), or run `ccmon-status` on the Pi. It
shows the git commit the bundle was built from and that commit's date, e.g.
`v0.2.0-6-g0fed09f (2026-11-30 10:00)`: 6 commits after release v0.2.0, at
commit `0fed09f`. A `-dirty` after the commit means the bundle included
changes that weren't committed yet. To go back to an older version,
run `git checkout <that commit>` on your laptop, build and install the
bundle the same way, then `git checkout main` to return.

## Renaming a unit

Use this if a unit has the wrong name, for example two units both called
`cc-netmon`, or Tailscale shows one as `cc-netmon-1` when you meant
something else. It keeps the recorded data. This example renames a unit to
`cc-netmon-2`.

1. Find the unit's Tailscale address: admin console → **Machines**, copy its
   `100.x.x.x` address, then `ssh <user>@100.x.x.x`. Run `hostname` to
   confirm you're on the right Pi.
2. On that Pi:
   ```
   sudo hostnamectl set-hostname cc-netmon-2
   sudo sed -i "s/^127\.0\.1\.1.*/127.0.1.1\tcc-netmon-2/" /etc/hosts
   sudo tailscale set --hostname=cc-netmon-2
   sudo reboot
   ```
   If `tailscale set` says "unknown command", use
   `sudo tailscale up --hostname=cc-netmon-2 --ssh` instead.
3. In the admin console, check the machine now shows **cc-netmon-2**. If
   not, open its **⋯** menu → **Edit machine name** and change it there.
4. On the *other* unit's setup page, put the new name in "Other unit on this
   job" on the next **Erase & start new test**.

## Each job

At the shop (or on site), open `http://cc-netmon-1/setup` (and
`http://cc-netmon-2/setup` for a two-unit job):
1. **Erase & start new test**: enter customer name and job number.
2. Plug the Pi's Ethernet into a LAN port on the customer's **main router**
   (gateway eero) and power it on. That's the whole install.
   With two units: set one to **gateway** at the main router and the other to
   **satellite**, wired to the Ethernet port of the satellite you suspect.
3. Optional: **Join Wi-Fi** with the customer's network for an extra
   vantage point. It joins whichever access point is strongest, and the
   dashboard shows which one. Joining takes up to a minute. If it doesn't
   work, the page says why in red (network not visible from here, with a
   "did you mean" and the list it can see; wrong password; joined but no
   address from the router; too weak) and nothing is saved, so the unit
   carries on wired-only. Tick **Hidden network** for a network that isn't
   broadcast. The Wi-Fi box always shows whether Wi-Fi is connected.

   If a saved Wi-Fi later drops (password changed, out of range), the unit
   pauses Wi-Fi logging instead of reporting the router as down. The
   dashboard shows "Not connected", you get a **Wi-Fi not connected** alert
   after 5 minutes, and a **Wi-Fi back** alert when it reconnects.

### Moving a unit between jobs (one unit or two)

You don't need to re-run the installer. **Erase & start new test** wipes the
old data and saved Wi-Fi, saves the role and linked unit you pick, and
restarts the monitor with them. Set the form like this:

| This job | Main-router unit | Satellite unit |
|---|---|---|
| One unit | Role **gateway**, "Other unit" **blank** | (not used) |
| Two units | Role **gateway**, "Other unit" = satellite unit's name | Role **satellite**, "Other unit" = main-router unit's name |

- Going back from two units to one: clear the "Other unit" box on the next
  reset. Otherwise the report keeps trying to reach a unit that isn't there.
- With two units, reset both at the start of the job so their test windows
  match.

While it runs: watch `http://cc-netmon-1/` (and `-2`) and your phone alerts.
The dashboard's **Network** panel shows, for each connection, the unit's IP,
the router (address, hardware ID and maker, and whether it's answering), DNS
servers, the address lease (from which DHCP server, how long, next renewal)
and Wi-Fi network / access point / signal. It also shows which DHCP server(s)
answered the last check and every one seen during the test, the number of
devices on the network, and the unit's Tailscale address. It refreshes every
30 seconds.
On pickup: open `http://cc-netmon-1/report` → *Print / save as PDF*. Raw CSVs
are at `/export.zip`. Then run **Erase & start new test** so no customer data
leaves with the device.

Command-line equivalents (over `ssh cc-netmon-1`, or `cc-netmon-2`): `sudo ccmon-reset`,
`sudo ccmon-wifi "SSID"`, `ccmon-status`, `sudo ccmon-report`.

## Limits worth knowing

- **During an internet outage you can't reach the Pi.** It keeps logging
  locally. Each outage alert is sent when the outage ends, with its start time
  and length, so you get it as soon as the line is back. Watching live during
  an outage needs a cellular backup.
- **Clock.** The Pi 5 has no clock battery by default. If it boots with no
  internet, timestamps start wrong until the time syncs. A Raspberry Pi RTC
  battery (~$5) clips onto the board and fixes this.
- **Speed tests use real bandwidth** and could disturb a live call. Every
  2 hours is the default. Lower it only if speed is the complaint.
- **IPv6 is pinged on the cable only, and only if the network has it.** A home
  without IPv6 shows "Not in use" in the report; that's fine, not a problem.
  The Wi-Fi's IPv6 address is watched too (no pings), to catch Wi-Fi losing
  IPv6 while the cable keeps it.
  IPv6 outages are listed and get their own finding, but don't count against
  the connection's "% up" (IPv4 kept working) and aren't in the whole-home view.
- **Some routers ignore the DHCP check.** If no server answers from the start of a
  test, the unit logs a note and never alerts on it.
- **It sees only its own port.** It can't see Wi-Fi problems at other spots
  in the house, or traffic from other devices. It records no traffic content.
- **Device list** may show phones more than once (private/random MAC
  addresses). New-device events are informational.
- **ntfy topics are public by name.** The installer makes a random one. Don't
  share it, and avoid putting full customer names in alerts (alerts use the
  job number when one is set).
- The dashboard (port 80) is blocked on the customer's LAN and reachable only
  over Tailscale. SSH on the LAN accepts keys only.

## Customer consent

Get written OK before leaving the device. Suggested line for the work order:
"Customer authorizes Connected Craftsman to place a network monitoring device
on their network for up to __ days. The device records connection timing,
outages and a list of connected devices. It does not record browsing or the
contents of any traffic. Data is erased when the device is collected."

## Files

`CONTRIBUTING.md` layout, checks and project rules · `docs/DESIGN.md` reasoning and decision log ·
`install.sh` provisioning · `ccmon-iperf` service is the backhaul-test target · `ccmon/` Python services + dashboard ·
`bin/` helper commands · `systemd/` services · `etc/` config, firewall, sysctl ·
`tests/` unit tests (`python -m pytest`) ·
`tools/` helpers: `simulate.py` (fake two-unit job, regression check),
`replay_export.py` (replay real "raw data" exports from a job; keep them in
`.sim/exports/`, which git ignores), `package.sh` (builds the bundle),
`test_install.sh` (install test in a container) and `scrub_capture.py` (real command
output for the tests, saved on a Pi with `ccmon-capture`). On the Pi, `ccmon-bench`
breaks things on purpose to check the monitor before a release.
Settings live in `/etc/ccmon/ccmon.conf` on the Pi. Data lives in
`/var/lib/ccmon/ccmon.db` (about 40 MB/day with Wi-Fi on).

## License

The code is under the MIT License (see `LICENSE`). The Connected Craftsman name
and logo (`ccmon/static/logo.png`) are not covered by it: don't use them for
your own builds. Chart.js is bundled under its own MIT license
(`ccmon/static/chart.js-LICENSE.md`).
