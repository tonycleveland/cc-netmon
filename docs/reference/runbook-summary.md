# eero call-drop runbook: the parts this code depends on

The full runbook lives in the Connected Craftsman claude.ai project as
**"eero Teams call-drop runbook v3 (2026-11).md"** (v3.2, 2026-11-27). That copy
is the source of truth; this is a summary of what `web.py` encodes, so a change
to the runbook can be checked against the code.

## Track B, Step B0: 48-hour dual ping test

Logger A wired to the gateway eero, Logger B on or wired to a satellite. Both ping
the gateway, 1.1.1.1 and 8.8.8.8 every second.

| Logger A (gateway) | Logger B (satellite) | Conclusion | Code verdict |
|---|---|---|---|
| Internet drops, gateway up | Same times | ISP / ONT / WAN, Priority 0 | `isp` |
| Clean | Gateway and internet drop | Satellite backhaul, Priority 1 | `backhaul` |
| Gateway target drops | Same times | Gateway eero rebooting/hanging, Priority 5 + eero support | `router` |
| Clean | Clean, customer still reports drops | Device/app side, back to Track A | "clean" finding |

Priority 1 fixes, most durable first: wired backhaul, satellite placement,
firmware, eero pro support (DFS strikes; known on Pro 6E / 6+).

## Microsoft Teams network targets (runbook section 1)

| Metric | Target |
|---|---|
| Round-trip latency | < 60 ms |
| Packet loss | < 0.1% in any 15 s window |
| Burst loss | < 1% in any 200 ms window |
| Jitter | < 15 ms in any 15 s window |

**Open item:** the report currently uses looser thresholds (loss > 1%, jitter
> 30 ms, "under 100 ms typical") measured over the whole test. Align with these
targets, ideally as worst 15-second window rather than whole-test averages.
