# Connected Craftsman Network Monitor (ccmon)

A leave-behind Raspberry Pi 5 that logs a customer's network for a few days.
Plug in Ethernet and power. It records outages, latency, jitter, packet loss,
DNS, speed, Wi-Fi and LAN changes, sends phone alerts, and produces a branded
report you can hand the customer or their ISP. You reach it from anywhere
over Tailscale. No router changes needed.

## What it measures

| Every | What |
|---|---|
| 1 s | Ping gateway, 1.1.1.1, 8.8.8.8 on the cable (eth0), and on Wi-Fi (wlan0) once Wi-Fi is set up |
| 10 s | Link up/down, IP, gateway IP and MAC, DNS servers, Wi-Fi access point and signal |
| 60 s | DNS lookup time (microsoft.com, google.com) |
| 10 min | LAN device scan: new devices, two devices on one IP |
| 2 h | Speed test (LibreSpeed). Set `speedtest_interval_min = 0` to turn off |

Outages are classified the same way as Track B of the eero call-drop runbook:
"internet down, gateway up" (ISP/modem) versus "gateway down" (router) versus
"Wi-Fi down while wired was fine" (coverage/backhaul).

## Roles: one unit or two

Each unit has a **role**, set on the setup page (or `--role` in the installer):

| Test | Gateway (wired to the main router) | Satellite (wired to a mesh satellite) |
|---|---|---|
| 1-second pings to router + internet | Yes | Yes. Losing the router from here = backhaul drop |
| Wi-Fi vantage point | Optional | Optional |
| Link, IP, gateway, Wi-Fi state | Yes | Yes |
| Internet speed test | Every 2 h | Off. It would run across the backhaul and just duplicate the gateway unit's result |
| DNS timing | Every 60 s | Off (same DNS server, same path) |
| LAN device scan | Every 10 min | Off (same network; it would double the scan traffic) |
| Backhaul throughput (iperf3 to the gateway unit) | Acts as the target | Every 60 min |

Every "auto" value in `/etc/ccmon/ccmon.conf` follows the role. Put a number
there to override, or 0 to turn a test off. Speed and backhaul tests start
at a random time and drift ±10%, so two units never test at the same moment.

**Two-unit kit:** install one as `--hostname cc-netmon-a --role gateway --peers cc-netmon-b`
and the other as `--hostname cc-netmon-b --role satellite --peers cc-netmon-a`,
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
| Unit name (`--hostname`) | Each Pi needs its own name, e.g. `cc-netmon-a` and `cc-netmon-b`. It's the name you type in "Other unit on this job". |
| ntfy alert topic (`--ntfy-topic`) | Use the same topic on both so one phone subscription covers both. You can fix a mismatch later by editing the settings file (see *Finding the alert topic later*). |
| Tailscale sign-in | The units find each other over Tailscale. |

If you installed a second Pi without `--hostname`, both are named
`cc-netmon` and the two-unit view can't tell them apart. Re-run the installer
on one of them with a new `--hostname`. Do it between jobs, because the
installer erases the current test. Every unit can act as the backhaul-test
target, so either Pi can be the gateway on any job.

## One-time build (about 30 minutes)

You need: Pi 5 + case + power supply, the 64 GB card, a computer with an SD
reader, an Ethernet cable into your own router, and a free Tailscale account.

1. **Tailscale.** Sign up at tailscale.com and install it on your phone and
   laptop. Admin console → Settings → Keys → *Generate auth key* (one-off,
   not reusable). Copy the `tskey-auth-...` value.
2. **Flash the card.** Install Raspberry Pi Imager. Choose *Raspberry Pi 5* →
   *Raspberry Pi OS (other)* → *Raspberry Pi OS Lite (64-bit)* → your card.
   In the customisation screens set:
   - hostname `cc-netmon`
   - a username and strong password
   - time zone `America/New_York`, keyboard `us`
   - **skip Wi-Fi** (it will run on Ethernet)
   - enable SSH, *public-key authentication only*, paste your laptop's public key
3. **First boot on your own network.** Put the card in, plug Ethernet into
   your router, power on, wait two minutes.
   `ssh <user>@cc-netmon.local`
4. **Copy and run the installer** (from your laptop):
   ```
   scp ccmon-netmon.tar.gz <user>@cc-netmon.local:
   ssh <user>@cc-netmon.local
   tar xzf ccmon-netmon.tar.gz && cd ccmon
   sudo ./install.sh --tailscale-key tskey-auth-XXXX
   ```
   For a two-unit kit add `--hostname`, `--role` and `--peers` (see Roles).
   At the end it prints your **ntfy alert topic**. Install the ntfy app on your
   phone and subscribe to it (see *Finding the alert topic later* if you
   missed it).
5. **Tailscale admin console → Machines → cc-netmon → Disable key expiry.**
   If you skip this, remote access quietly stops after about 180 days.
6. `sudo reboot`. Then from your phone or laptop (Tailscale on) open
   `http://cc-netmon/`. You should see live status within a minute.
7. **Back up the finished card** (optional): shut down, then make an image of
   the card (Win32 Disk Imager on Windows, `dd` on Mac). Restore it only to
   this same Pi. For a second unit, run the installer fresh so it gets its
   own Tailscale identity. A cloned card would show up as the same machine.

### Finding the alert topic later

If the installer's closing message scrolled away, or you're setting up a new
phone, read the topic from the Pi's settings file (over `ssh cc-netmon`):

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

## Each job

At the shop (or on site), open `http://cc-netmon/setup`:
1. **Erase & start new test**: enter customer name and job number.
2. Plug the Pi's Ethernet into a LAN port on the customer's **main router**
   (gateway eero) and power it on. That's the whole install.
   With two units: set one to **gateway** at the main router and the other to
   **satellite**, wired to the Ethernet port of the satellite you suspect.
3. Optional: **Join Wi-Fi** with the customer's network for an extra
   vantage point. It joins whichever access point is strongest, and the
   dashboard shows which one.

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

While it runs: watch `http://cc-netmon/` and your phone alerts.
On pickup: open `http://cc-netmon/report` → *Print / save as PDF*. Raw CSVs
are at `/export.zip`. Then run **Erase & start new test** so no customer data
leaves with the device.

Command-line equivalents (over `ssh cc-netmon`): `sudo ccmon-reset`,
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

`install.sh` provisioning · `ccmon-iperf` service is the backhaul-test target · `ccmon/` Python services + dashboard ·
`bin/` helper commands · `systemd/` services · `etc/` config, firewall, sysctl.
Settings live in `/etc/ccmon/ccmon.conf` on the Pi. Data lives in
`/var/lib/ccmon/ccmon.db` (about 40 MB/day with Wi-Fi on).
