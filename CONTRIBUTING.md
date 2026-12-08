# Contributing

How the code is laid out, how to check a change, and the rules that keep the
monitor's data trustworthy. Read `docs/DESIGN.md` before changing behavior: it
has the reasoning and the decision log.

## What this is

`cc-netmon` (the code calls itself `ccmon`) is a leave-behind network monitor
for Connected Craftsman LLC. A Raspberry Pi 5 (4 GB, 64 GB SD) gets plugged into
a customer's network for a few days to gather evidence for troubleshooting,
mainly whole-home drops and Teams/Zoom call drops on eero mesh networks.

The on-site workflow is "plug in cable + power". Keep it that way, and call out
any change that adds a step to the job.

## Layout

```
install.sh            one-shot provisioning of stock Raspberry Pi OS Lite (64-bit, Trixie)
ccmon/                Python app, copied to /opt/ccmon/ccmon on the Pi
  common.py           config, roles, DB schema, alerts (ntfy), shared helpers
  pinger.py           1 s ping per (interface, target) -> pings table + outage events  [root]
  probe.py            state/DNS/speed/LAN/backhaul/DHCP/lease/ARP probes by role      [root]
  dhcp.py             DHCP DISCOVER/OFFER check (raw socket + BPF, own replies only)
  wifiscan.py         helper for bin/ccmon-wifi: is the SSID visible, what security
  web.py              Flask dashboard, report, setup page, JSON API, CSV export      [user ccmon]
  templates/          Jinja (base, dashboard, report, setup). Brand colors live in base.html
  static/             logo.png, vendored Chart.js 4 (MIT)
bin/                  ccmon-reset, ccmon-wifi, ccmon-status, ccmon-report -> /usr/local/bin
systemd/              ccmon-pinger, -probe, -web, -firewall, -iperf services
etc/                  ccmon.conf (defaults), firewall.nft, 90-ccmon.conf (sysctl)
tools/simulate.py     two-unit simulation + regression check (no Pi needed)
tools/replay_export.py  replay real export zips (one or two units) + checks against known results
tools/package.sh      builds dist/ccmon-netmon.tar.gz for scp to a Pi
docs/DESIGN.md        why things are the way they are; decision log
```

On the Pi: config `/etc/ccmon/ccmon.conf`, data `/var/lib/ccmon/ccmon.db` (SQLite, WAL).

## Commands

```
pip install flask waitress           # dev deps (Pi uses apt: python3-flask python3-waitress)
python tools/simulate.py --check     # REQUIRED after any change to web.py/templates/diagnosis
python tools/simulate.py             # run gateway :8101 + satellite :8102 with fake data
python tools/simulate.py --shots out # screenshots (pip install playwright; playwright install chromium)
python tools/replay_export.py GW.zip SAT.zip [--check]   # real exports, kept in .sim/exports/
bash tools/package.sh                # -> dist/ccmon-netmon.tar.gz
shellcheck -S warning bin/* install.sh tools/package.sh
```

Deploy an update to a Pi that's already provisioned: build the bundle, `scp` it,
untar, re-run `sudo ./install.sh` with no options (idempotent; keeps
`/etc/ccmon/ccmon.conf`, hostname, role, peers, topic and Tailscale login;
steps are in README "Updating to a new version";
note it runs `ccmon-reset`, which erases the current test's data, so don't update
mid-job).

There is no unit-test suite. `simulate.py --check` is the regression test: it
asserts the combined view classifies the seeded scenario as 1x internet line,
2x backhaul, 1x main router. Anything touching the pinger, probe, dhcp.py or nmcli/iw/
arp-scan/arping/iperf3 parsing can only be verified on real hardware; say so when you
change it.

## Rules that matter

- **Roles.** `gateway` (wired to main router) or `satellite` (wired to a mesh
  node). Probe intervals set to `auto` resolve via `ROLE_DEFAULTS` in
  `common.py`. Add a new periodic test there, not as a hard-coded interval.
  The doc table in README.md "Roles" must match `ROLE_DEFAULTS`.
- **Unit names** are `cc-netmon-1` and `cc-netmon-2`; use them in docs and examples.
- **Install once, configure per job.** `install.sh` sets per-Pi identity only
  (hostname, ntfy topic, Tailscale). Role and peers change per job from the
  setup page via `ccmon-reset`; going between one and two units must stay
  possible without re-running the installer. Keep README "Install once, then
  use the setup page" and "Moving a unit between jobs" in sync.
- **Event kinds** are strings in the `events` table; add new ones to
  `EVENT_LABELS` (plain-language label used everywhere). Outage kinds are
  `internet_down`, `gateway_down`, `link_down`. Open events have
  `ts_end` NULL (pinger) or 0 (probe link_down).
- **Diagnosis wording** follows the Connected Craftsman eero call-drop runbook
  (Track B: Logger A at the gateway, Logger B at a satellite; Priority 0 =
  ISP/modem, Priority 1 = mesh backhaul/DFS; summary in
  `docs/reference/runbook-summary.md`). Report text is customer-facing:
  plain, friendly, no jargon, first-person "we". Brand: blue #094773,
  accent #1175AE, orange #F97613 (graphics only, never text on white),
  paper #FAF8F3, ink #1E2A32; Poppins / Open Sans / IBM Plex Mono.
- **Privacy.** Metadata only (pings, DNS timing, device list, link state).
  Never add packet capture or anything that records traffic contents.
  The report footer promises this.
- **Security.** Dashboard port 80 is reachable only over `tailscale0`/`lo`
  (`etc/firewall.nft`). The web app runs as `ccmon` and may only call
  `ccmon-reset` and `ccmon-wifi` through sudoers. Pass secrets on stdin,
  not argv.
- **Measurement hygiene.** Heavy tests (speed, backhaul) must keep their
  random start and ±10% drift so two units never test at once, and wait
  while the network looks busy (`network_busy` in `common.py`; backoff 10, 20,
  40... min, capped by `busy_max_interval_h`, default 12). Keep Wi-Fi
  power-save off and the ARP sysctls; both protect data quality.
- **Line endings.** `.gitattributes` forces LF. Scripts run on Linux; a CRLF
  script breaks with `bash\r: not found`.
- **Real data stays out of git.** Exports from real jobs (or test runs at home)
  hold MAC addresses and network names: keep them in `.sim/` (ignored), and
  use placeholders when quoting them in docs.
- Add each change to `CHANGELOG.md`, and decisions to the log in `docs/DESIGN.md`.
