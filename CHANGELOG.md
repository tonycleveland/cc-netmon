# Changelog

## Unreleased
- README: "Finding the alert topic later" explains how to read the ntfy topic from
  `/etc/ccmon/ccmon.conf` after install, subscribe on a phone, and change it.
- README: what the installer sets (unit name, topic, Tailscale) versus what the
  setup page sets per job, and how to switch between one and two units without
  re-installing. Same rule recorded in docs/DESIGN.md.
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
