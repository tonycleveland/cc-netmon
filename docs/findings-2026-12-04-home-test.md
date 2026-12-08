# Field test: two units on a home mesh network (2026-11-30 to 2026-12-07)

Two monitors ran for two stretches (92.5 h, then 72 h) on the owner's own home
network, a Google/Nest Wifi mesh (192.168.86.0/24): one unit wired to the main
router, one wired to a mesh point with its Wi-Fi on. Parts 1 and 3 say what the
data showed about the network. The numbered items are what the test exposed in
the monitor itself: what was seen, why it matters, the change, and how it is
checked. The Progress table tracks which are done.

The raw exports stay out of git (they hold MAC addresses);
`tools/replay_export.py` replays them against the expected results listed here.
The code has changed since the exports were taken, so file and function names
below are pointers, not exact locations.

## Progress (updated 2026-12-07)

| Item | Status |
|---|---|
| 9. Replay exports | **Done.** `tools/replay_export.py GW.zip SAT.zip --check`. Checks for items not built yet print as PENDING; make each one required when its item lands. |
| 1. Slow Ethernet link | **Done.** Recorded, alerted, on dashboard/status/API, and in the report (note + "limited by monitor's link" on tiles, including the peer's cable for backhaul). Reading `/sys/class/net` needs a Pi check. |
| 2. Test load / skew | **Done.** Tests record `ts_start`; both units' windows are left out of figures, outages inside them listed as not counted, charts shaded. Replay: 0.67% / 0.03%. Busy-network backoff as before. Backhaul interval and iperf3 length unchanged (open question). Optional "latency under load" figure not built. |
| 12. Tailscale docs | **Done.** README section, build steps use a tagged auth key, installer message, `ccmon-status` peer check. No `--advertise-tags` flag (a tagged auth key covers it). |
| 13. Stuck Wi-Fi | **Done, needs bench test.** Live detection + reset in the pinger; the report also finds it in recorded pings. Replay of 12-07: one 10.6 h period, wlan0 loss 0.03%. Reset and driver reload unverified on hardware. "Both units' Wi-Fi down at once" exclusion not built (the cable check covers a shared cause). |
| 6 | Not started (medium). The stuck-Wi-Fi note already mentions placement when the signal was above -35 dBm. |
| 15. IPv6 (lite) | **Done, needs bench test.** Raised 2026-12-08, see below. Simulator checks only; both home exports predate it. |
| 3, 4, 5, 7, 8, 10, 11, 14 | Not started. Suggested order: 6, 3, 4, 5, 10, then the rest. |

## Test setup and data

| | Gateway unit (`cc-netmon-1`) | Satellite unit (`cc-netmon-2`) |
|---|---|---|
| Wired to | main router (192.168.86.1) | a mesh satellite's Ethernet port |
| Wi-Fi | off | on, SSID "<home SSID>", mostly AP `<satellite AP>` |
| Export | `ccmon-export-20261204-0838-gateway.zip` | `ccmon-export-20261204-0837-satellite.zip` |
| Window | Mon 11-30 12:06 to Fri 12-04 08:38 ET | same, start differs by 12 s |

Both zips are in `.sim/exports/` (git-ignored on purpose: they hold real MAC
addresses). Tables in the export: pings, events, speedtests, backhaul, dns, wifi,
devices, dhcp, leases, arp, meta.

How the analysis was done:
- One ping row per target per second. `rtt_ms` NULL means a lost ping.
- "Same moment" across units or targets means within ±1.5 s.
- Speed and backhaul tests are logged with the time they **finished**. The test
  window was taken as 70 s before to 5 s after that timestamp.

## Part 1: what the data says about the network (context only, not code work)

1. **Internet line degraded Tue 12-01 06:00 to Wed 12-02 ~05:00 ET.** Packet loss
   to 1.1.1.1 and 8.8.8.8 reached 7–9% per hour between 22:00 and 01:00. Outside
   that window it was about 0.01%. The router kept answering throughout. Both
   units lost pings at the same moments: about 1,185 of the gateway unit's 2,558
   lost pings matched the satellite unit, against about 56 expected if the losses
   were unrelated. That points to a shared upstream cause (runbook Priority 0).
   It included a 36 s full internet outage (Tue 23:16:36) and about ten 3–4 s
   blackouts.
2. **The main router stopped answering for about 75 s, Tue 07:21:15.** Both units
   saw it. The satellite unit's Wi-Fi link dropped too. The gateway unit's cable
   link stayed up, so the router hung or restarted.
3. **One mesh backhaul drop, Wed 12-02 19:22:45, about 37 s.** Only the satellite
   unit saw it (cable and Wi-Fi); the gateway unit was clean (runbook Priority 1).
4. **Healthy:**
   - DHCP: 369 of 369 checks answered by one server (192.168.86.1, MAC
     `<router MAC>`), median 3 ms.
   - Router ARP: always one MAC.
   - Normal latency: about 15 ms median to the internet, 0.67 ms to the router
     over the cable, 3.6 ms through the satellite (cable), 6 ms over Wi-Fi.
   - 49 devices seen, 9 with randomized MAC addresses.

## Part 2: problems with the monitor, and requested changes

Ordered by priority. Each item has what was seen, why it matters, the change,
and how to check it (acceptance).

### 1. Detect and report a slow Ethernet link (high)

**Seen:**
- All 46 speed tests on the gateway unit read about 9.1 Mbps down and 8.0 up.
- All 92 iperf3 backhaul tests read about 9.3 Mbps in both directions, with
  almost no retransmits.
- 9.3 Mbps is the usable ceiling of a 10 Mbps Ethernet link.
- The backhaul test never leaves the LAN, so something on the LAN is capped at
  10 Mbps.
- **Confirmed 2026-12-04 with `ethtool`:** `cc-netmon-1` (gateway unit) eth0 =
  10 Mb/s; `cc-netmon-2` (satellite) = 1000 Mb/s. Nothing in the software
  noticed, which is the point of this item.
- **Cause: the cable.** Replacing it brought `cc-netmon-1` up at 1000 Mb/s.

**Why it matters:**
- Speed and backhaul figures in reports were wrong for the whole test, and
  nothing warned about it.
- The slow link also caused item 2: each speed test filled the link, and the
  unit's own pings waited behind it for up to 3 s.

**Change:**
- Every state check, record link speed and duplex
  (`/sys/class/net/eth0/speed` and `/duplex`, or `ethtool`).
- Log a `link_speed_change` event when they change.
- Show them in the dashboard Network panel, `ccmon-status` and `/api/info`.
- Warn on the dashboard and in the report if eth0 is under 1000 Mb/s or at half
  duplex. Wording, roughly: "The monitor's cable connected at 10 Mbps. Speed
  results are limited by the cable, not the internet service. Check the cable
  and port."
- When the link is under 1000 Mb/s, the report should label speed and backhaul
  numbers "limited by monitor's link", not present them as the customer's speed.
- Optional: send an alert once if a unit comes up at 10 or 100 Mb/s.

**Acceptance:**
- In the simulator, seed eth0 at 10 Mb/s for one unit. The dashboard, status and
  report all show the warning, and speed tiles carry the caveat.
- On real hardware, `ccmon-status` prints the speed and duplex.

### 2. Keep the monitor's own tests out of the results (high)

**Seen (gateway unit):**
- Of 1,288 pings to the router over 200 ms, 1,215 happened during its own speed
  or backhaul tests. Of its 337 router pings over 1 s, all 337 did.
- About 340 lost pings per target fell in those windows, including 335 of the
  423 lost router pings.
- The 1 s+ spikes came every 2 h ±10%, exactly matching the speed tests.

**Seen (satellite unit):**
- The satellite unit's hourly iperf3 test runs across the gateway unit's link.
- It added about 44–50 more lost pings per target on the gateway unit.

**Why it matters:**
- Whole-test loss on the gateway unit was 0.77%, but with test windows removed
  it was 0.67%.
- The router target goes from 0.13% loss to about 0.03%.
- The report counts these as customer-network problems, and the router figures
  in particular look worse than they are.

**Change:**
- Record a start and an end time for every speed test and backhaul test (new
  columns, e.g. `ts_start`, `ts_end`). Today only the finish time is stored.
- In the report and dashboard summaries, leave pings inside a test window out of
  loss, latency and jitter figures.
- Apply the windows **from both units**. The satellite's backhaul test also
  affects the gateway unit, so in a linked setup fetch the peer's test windows
  too (e.g. add them to `/api/info` or a new `/api/tests?since=`).
- Charts: shade or mark test windows rather than hiding the data.
- Outage events that overlap a test window: keep them, but tag them
  (`detail = "during speed test"`) and leave them out of findings unless they
  outlast the test.
- **New concern now that the link is 1000 Mb/s:** the tests will now push the
  customer's internet line and mesh backhaul to full speed (speed test every
  2 h, about 16 s of iperf3 every hour), not just a 10 Mbps cable. That can
  cause the very call stutters being diagnosed. Consider: backhaul test every
  3-4 h instead of hourly, shorter iperf3 runs (`-t 5`), skipping a test when
  the household is busy (recent loss or latency rise), and always marking the
  windows (above) so they're never mistaken for customer problems.
- Optional: show a separate "latency under load" figure taken from inside the
  windows. That's real bufferbloat information when the link isn't the limit.

**Acceptance:** with these exports replayed (see item 9):
- Gateway unit eth0 to 1.1.1.1 loss ≈ 0.67% (not 0.77%).
- Router target loss ≈ 0.03%.
- No 1 s+ router latency spikes outside test windows.

### 3. One failure should produce one outage event, not two (medium)

**Seen:**
- Tue 07:21 on the gateway unit: `gateway_down` 07:21:15.9–07:22:31 **and**
  `internet_down` 07:21:16.6–07:22:33.
- The satellite unit did the same on eth0 (event ids 10 and 14).

**Cause:** in `pinger.py` `outage_watcher`, `internet_down` opened one tick
before `gateway_down` crossed its threshold. The internet targets' last good
reply was a moment older than the router's. Once open, it is never closed or
absorbed when `gateway_down` opens.

**Change:**
- When `gateway_down` opens on an interface, merge any `internet_down` on that
  interface that started within about 5 s before it. Delete it, or close it with
  `detail = "absorbed into gateway_down"` and leave it out of counts.
- Alternatively, wait about 2 s before opening `internet_down` so the router
  check can settle first.

**Acceptance:** a simulated router loss (gateway and internet replies stop
together, with internet stopping up to 1 s earlier) gives exactly one
`gateway_down` event and no `internet_down`.

### 4. Merge flapping events into one incident (medium)

**Seen:**
- Wed 19:22:45 on the satellite unit: one roughly 37 s backhaul drop was logged
  as four `gateway_down` events on eth0 (7.8 s, 6.6 s, 6.4 s, 4.3 s, with about
  3 s gaps).
- In the same seconds, one 37.5 s event on wlan0.
- The report and alerts count this as 4 outages.

**Change:**
- In the report, the combined view and alert logic, treat same-kind events on
  the same interface separated by under 10 s as one incident.
- Show the total span and "flapping, N drops".
- Alerts: send one alert per incident, not per piece.

**Acceptance:** with the replayed export, the satellite unit's report shows one
backhaul incident at Wed 19:22 of about 37 s.

### 5. Leave setup time out of the test window (medium)

**Seen:**
- Mon 11-30 12:07–12:29 on the satellite unit: a 273 s Wi-Fi "gateway down",
  gateway drops on the cable, and both links going down at 12:27:39.
- This was placement and plugging in. It shows as outages, and as a 2.4% loss
  block in the first chart bucket.

**Change, any of:**
- (a) After `ccmon-reset`, treat the first 15 minutes (configurable,
  `setup_grace_min`) as setup. Record but exclude it from findings and counts,
  and label it "setup" on charts.
- (b) Add a "Start recording now" button on the setup page and dashboard that
  sets `test_start`.
- (c) Start the window automatically once eth0 (and Wi-Fi, if configured) has
  been up and stable for 5 minutes.

(a) plus (b) is the simplest option that still keeps the job flow to "plug in
and power on".

**Acceptance:** replaying the satellite export, no setup-period events appear in
findings or counts, and the first chart bucket isn't flagged.

### 6. Warn when the Wi-Fi vantage point is too close to an access point (medium, raised 2026-12-07)

**Seen:** the satellite Pi's Wi-Fi signal was a median -23 dBm (worst -26) on
its main AP. That means it sat about a foot from the satellite, so its Wi-Fi
data says nothing about coverage where people actually make calls.

**Change:**
- If the median signal over the first 10 minutes is above -35 dBm, show a note
  on the dashboard and in the report: "Monitor's Wi-Fi is right next to the
  access point. Move it to where the calls happen to test coverage."
- Add the same advice to README / setup page text.

**Second run (2026-12-07):** -14 dBm median on the satellite's radio, even closer.
That's strong enough to overload a Wi-Fi radio, and it's the leading suspect for the
10.6-hour stuck link in item 13. Suggested thresholds: note above -35 dBm,
**warning above -25 dBm** ("too close: can cause the monitor's own Wi-Fi to
fail"). Good placement is roughly -50 to -65 dBm.

### 7. Count late replies as late, not lost (low, data accuracy)

**Seen:**
- The pinger records a lost row when ping prints "no answer yet for
  icmp_seq=N", then records the late reply as another row.
- The gateway unit had 342 replies over 1 s to 1.1.1.1, so those seconds were
  counted as lost *and* had a reply.

**Change:**
- Track `icmp_seq` per worker. If a reply arrives for a seq already recorded as
  lost, update that row (or add a `late` flag) instead of inserting a second one.
- Report "late (>1 s)" separately from "lost".

**Acceptance:** at most one row per target per seq number. Loss % no longer
includes replies that arrived late.

### 8. Missing rows for the gateway unit's router target (low, investigate)

**Seen:**
- The gateway unit's eth0 to router target has 325,974 rows; 1.1.1.1 and 8.8.8.8
  have 332,947 each over the same window.
- That's about 7,000 fewer (about 2%), yet no gap is over 5 s.
- The satellite unit's three targets match each other.

**Change:** find out why. Check the gateway re-check/restart logic in
`ping_worker` (it restarts when the router IP changes) and how `no_link` /
`ready` handling interacts with it. Either fix it, or explain in DESIGN.md why
row counts differ.

### 9. Make real exports replayable, as a regression test (medium, enables the rest)

**Change:**
- Add `tools/replay_export.py <zip> [<peer zip>]`. It loads export CSVs into a
  `.sim/<name>/` data dir and config (roles from the data: speedtests and
  devices mean gateway, backhaul means satellite), starts the web servers like
  `simulate.py`, and with `--check` asserts the expected results.
- Expected results for these two exports, after items 2–5:
  - Combined view, internet line: includes Tue 23:16:36 (about 36 s, both units).
  - Combined view, main router: Tue 07:21:15 (about 75 s), a single incident.
  - Combined view, backhaul: Wed 19:22:45 (about 37 s), a single incident.
  - No setup-period (Mon 12:07–12:29) incidents.
  - Gateway unit loss to 1.1.1.1 with test windows removed ≈ 0.67% overall,
    peaking at about 6.5% for Tue 22:00–01:00 (3-hour block).
- Keep real exports out of git (`.sim/` is ignored).

### 10. Report: show *when* loss happened, not just the average (medium)

**Seen:**
- Whole-test loss of about 0.7% hides the real story: one bad day with 7–9%
  loss in its worst hours, and near-zero everywhere else.
- The current thresholds (loss over 1%, jitter over 30 ms, whole-test) would
  not flag this test at all.

**Change:**
- Add a "worst hour" figure: peak hourly loss, with its time, per unit and
  target.
- Add a short "bad periods" list: hours where loss is over 1%, merged into
  ranges.
- Add an hourly loss chart in the report.
- Align thresholds with the runbook's Teams targets (`docs/reference/runbook-summary.md`):
  loss under 0.1% and jitter under 15 ms, judged on the worst hour or
  15-second window, not whole-test averages.

**Acceptance:** for the replayed export, the report shows a bad period of
"Tue 06:00 to Wed 05:00" (or close) with peak hourly loss above 7%, and a
finding pointing at the internet line.

### 11. Combined view: add a "shared loss" figure (low, strong diagnosis signal)

**Change:**
- In the combined report, show the percentage of the gateway unit's lost
  internet pings that the satellite unit also lost within ±1.5 s, next to the
  percentage expected by chance.
- In this test it was about 46% against about 2%. A high match means a shared
  upstream cause (internet line). A low match with loss on one unit only means
  a problem local to that unit's path.
- Use it to support the Priority 0 finding even when there are no full outages.

### 12. Document the Tailscale access setup (high, docs and installer)

**Seen 2026-12-04:**
- Tailscale SSH refused with "tailnet policy does not permit you to SSH to
  this node". The default SSH rule only covers a user's own (untagged)
  devices.
- After both Pis were tagged `tag:netmon`, the dashboards stopped loading.
  The tailnet uses **grants**, which deny by default, and the existing grant
  only covered `autogroup:self`.
- Fixed by adding the policy below. Working now.

**Change:** add a "Tailscale access policy" section to README.md, and point to
it in the installer's end-of-install message. Give the tag step and both policy
formats (grants and legacy acls):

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

Notes for the README:
- The tag-to-tag grant is required. Without it, the combined report and the
  satellite's backhaul test fail quietly.
- Optional: have `install.sh` accept `--advertise-tags=tag:netmon` (or use a
  tagged auth key) so new units are tagged at install.
- Check whether tagged nodes still need "Disable key expiry", and update the
  install steps to match.
- Optional: have `ccmon-status` report whether the peer's `/api/info` is
  reachable, so a missing tag-to-tag grant shows up right away.

## Part 3: second home run (2026-12-04 to 2026-12-07)

**Data:**
- `.sim/exports/ccmon-export-20261207-1052-gateway.zip` (`cc-netmon-1`)
- `.sim/exports/ccmon-export-20261207-1052-satellite.zip` (`cc-netmon-2`)
- Fri 12-04 10:37 to Mon 12-07 10:52 ET, 72.2 h. Both units at `1000/full`
  (cable replaced; item 1 recording confirmed working).
- Test windows below are approximate: tests still log only their end time.
  Taken as 70 s before to 5 s after.

### What the network did (context only)

| | Result |
|---|---|
| Internet loss, both units (cable) | 0.02–0.03% (last run 0.67%) |
| Router target, gateway unit | 0 lost over 72 h |
| Router hangs / mesh link drops | none |
| Internet blips seen by both units | 4, each 3–11 s: Fri 14:55, Fri 19:28, Sun 12:33, Mon 07:42 |
| Internet blips seen by one unit only | 3, each ≤6.6 s: GW Fri 15:05; SAT eth0 Mon 03:33; SAT wlan0 Sat 14:14 (likely noise) |
| Speed, 36 tests | down median 720 (min 258 Sat 05:00, max 762); up median 39 (max 40) Mbps |
| Mesh link speed (iperf3), 73 tests | to router median 659 (min 381), from router median 676 (min 470) Mbps; retransmits median about 505 |
| Delay under load (inside test windows) | internet p95 about 57–64 ms vs about 20 ms idle; max about 1 s |
| DNS | 8,562 lookups, 0.02% failed, median 23 ms |
| DHCP | 288 of 288 checks answered by 192.168.86.1 only |
| Satellite router target, cable | 269 short spikes over 200 ms, outside tests (about 4/h, isolated); p99 31 ms. Normal for wireless backhaul. |

### 13. Detect and recover a stuck Wi-Fi link (high, new)

**Seen:** satellite unit wlan0, **Fri 12-04 20:43:35 to Sat 12-05 07:22 (10.6 h).**
- About 90% of wlan0 pings to the router, 1.1.1.1 and 8.8.8.8 got no answer.
  Hourly loss was 100% from 21:00 to 06:00.
- `iw` kept reporting it connected to AP `<satellite AP>` at -14 dBm with a
  constant 433 Mbps rate: stale values, a link that looked connected but passed
  no data.
- The pinger logged one `gateway_down` on wlan0 lasting 38,347 s. A
  `dhcp_renew_late` (overdue 2 h 24 m) at Sat 01:02 was a side effect.
- It only recovered when NetworkManager dropped the link (`link_down` Sat
  07:22:41) and rejoined, this time to the main router's radio
  `<router AP>` at -58 dBm. It roamed back to the satellite AP Sun 07:22.
- **The same Pi's cable path through the same satellite was clean** in that
  window (0.008–0.013% loss, router 0%). So the satellite and the mesh link were
  fine, and the fault was between the Pi's Wi-Fi and the satellite's radio.
- The most likely cause is the -14 dBm placement (item 6) or a Pi Wi-Fi driver
  stall. With no other device being measured on that satellite, we can't fully
  rule out the satellite's radio serving all its Wi-Fi devices badly.

**Why it matters:** half a night of Wi-Fi data was lost without anyone knowing,
and the report would count a 10.6 h Wi-Fi outage against the customer's network.

**Change:**
- In the pinger or probe: if wlan0 can't reach the router for 120 s (setting
  `wifi_stuck_s`) **while eth0 can**, treat the monitor's Wi-Fi as stuck:
  - log a new event `wifi_stuck` (EVENT_LABELS: "Monitor's own Wi-Fi stopped
    passing traffic") with the AP, signal and duration
  - recover with `nmcli connection down ccmon-wifi && nmcli connection up
    ccmon-wifi`, with backoff (2, 5, 15 min…) and at most a few tries per hour
  - log `wifi_recovered` and whether reconnecting fixed it
  - send one alert per incident
- If reconnecting doesn't help, as an optional next step reload the driver:
  `modprobe -r brcmfmac && modprobe brcmfmac`. Log it.
- Report and findings:
  - Time inside `wifi_stuck` is **monitor downtime**. Leave it out of Wi-Fi
    availability and loss figures, and out of the "Wi-Fi lost its connection
    while wired was fine" finding.
  - Show a separate note: "The monitor's Wi-Fi stalled for X; we reset it N
    times. This was the monitor, not your network", plus the placement hint
    if the signal was above -35 dBm.
  - Keep the raw pings.
- If the Wi-Fi radio of both units goes down at the same time, or eth0 is also
  down, it is **not** `wifi_stuck`. That goes through normal outage handling.

**Acceptance (replay of the 12-07 exports):**
- Exactly one `wifi_stuck` incident at Fri 12-04 about 20:43, about 10.6 h
  (replay can't reconnect, so duration matches the data).
- Satellite unit wlan0 loss figures in the report exclude it, giving about
  0.02–0.03% instead of about 19%.
- No "Wi-Fi lost its connection" finding for that period.
- The note above appears.

### 14. Ping restarts add extra rows while a link is down (low, data accuracy)

**Seen:**
- During the stuck period, wlan0 logged 273,616 rows to 1.1.1.1, against
  259,651 on eth0 over the same 72 h: about 14,000 extra, all "lost".
- When `ping` exits (unreachable), the worker records a loss row on exit, then
  more as it restarts. Those come on top of the per-second rows.

**Why it matters:** whole-test wlan0 loss reads 19.1% where 1 row per second
would give about 14.8% (the 10.6 h stuck window over 72 h). Loss figures shouldn't depend on how often `ping`
restarts.

**Change:**
- Record at most one row per target per second. When a worker is down or
  restarting, fill each missed second with one lost row, or bucket by
  `int(ts)` and keep the first row.
- Fix together with item 7 (late replies) and item 8 (missing rows): one
  row per second per target, each marked ok, late or lost.

**Acceptance:** for both replays, every (unit, iface, target) has a row count
within ±0.5% of the test length in seconds.

### Replay expectations to add for the 12-07 exports (item 9)

- Combined view: 4 internet-line incidents (Fri 14:55, Fri 19:28, Sun 12:33,
  Mon 07:42; each ≤11 s). No router or backhaul incidents.
- Satellite unit: one `wifi_stuck` (item 13). No "Wi-Fi coverage" finding.
- Link speed `1000/full` on both units; no slow-link warning (item 1).
- Speed tiles: about 720/39 Mbps; backhaul about 660 Mbps. No "limited by
  monitor's link" caveat.
- Satellite Wi-Fi placement warning shown (-14 dBm; item 6).

### 15. Lite IPv6 monitoring (medium, raised 2026-12-08)

**Why:** Teams, Zoom and most devices use IPv6 first when a home has it
(Comcast and Verizon Fios hand it out; eero supports it). IPv6 can fail on its
own, e.g. the router losing its IPv6 range after a modem restart, so calls
drop while every IPv4 check looks clean.

**Built:** IPv6 pings on the cable (two targets) only while the network has
IPv6; `ipv6_down` when IPv6 internet fails while the router and IPv4 internet
answer; `ipv6_lost` / `ipv6_prefix_change` from the probe; report tile, rows,
outage log and findings ("Not in use" when the home has no IPv6). Not counted
in "% up" or the whole-home view. Not on Wi-Fi.

**Acceptance (bench):** on a network with IPv6, `ccmon-status` shows the range;
blocking one IPv6 target's replies for a minute gives one `ipv6_down` and an
alert; on a network without IPv6 nothing extra is recorded.

## Not requested

- Fixing the home network itself: the cable check and asking the ISP about
  Dec 1–2 are the owner's to do.
- Changing test intervals. Two-hour speed tests are fine once item 2 is in place.

## Housekeeping for each change

- Add each change to `CHANGELOG.md` and the decision log in `docs/DESIGN.md`.
- Run `python tools/simulate.py --check` after changes, plus the new replay check
  (item 9).
- Pinger, probe and link-speed changes can only be fully checked on a Pi. Say so
  in the changelog.
