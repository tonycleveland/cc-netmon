# Changelog

## Unreleased
- README: "Finding the alert topic later" explains how to read the ntfy topic from
  `/etc/ccmon/ccmon.conf` after install, subscribe on a phone, and change it.
- README: what the installer sets (unit name, topic, Tailscale) versus what the
  setup page sets per job, and how to switch between one and two units without
  re-installing. Same rule recorded in docs/DESIGN.md.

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
