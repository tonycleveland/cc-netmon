"""Helper for bin/ccmon-wifi: look for an SSID in `nmcli -t -f SSID,SIGNAL,SECURITY
device wifi list` output (read from stdin).

    python3 wifiscan.py "SSID" < scan.txt

Prints one line, fields separated by SEP (shown here as |):
    FOUND|<security>|<signal>          security is "open", "psk", "sae" or "enterprise"
    MISSING|<close match or "">|<visible networks, strongest first>
"""
import difflib
import re
import sys

SEP = "\x1f"  # ASCII unit separator: not whitespace, so empty fields survive bash `read`


def parse(text):
    """{ssid: (signal, security_field)} keeping the strongest sighting of each name."""
    nets = {}
    for line in text.splitlines():
        parts = re.split(r"(?<!\\):", line)  # nmcli -t escapes ':' inside fields as '\:'
        if len(parts) < 3:
            continue
        name = parts[0].replace("\\:", ":").replace("\\\\", "\\")
        if not name:
            continue  # hidden networks show up with a blank name
        try:
            sig = int(parts[1] or 0)
        except ValueError:
            sig = 0
        if name not in nets or sig > nets[name][0]:
            nets[name] = (sig, parts[2].strip())
    return nets


def security(field):
    f = field.upper()
    if "802.1X" in f:
        return "enterprise"
    if not f or f == "--":
        return "open"
    if "WPA3" in f and "WPA2" not in f and "WPA1" not in f:
        return "sae"  # WPA3-only
    return "psk"


def main():
    ssid, nets = sys.argv[1], parse(sys.stdin.read())
    if ssid in nets:
        sig, sec = nets[ssid]
        print(f"FOUND{SEP}{security(sec)}{SEP}{sig}")
        return
    near = [n for n in nets if n.lower() == ssid.lower()] or \
        difflib.get_close_matches(ssid, list(nets), n=1, cutoff=0.6)
    top = sorted(nets.items(), key=lambda kv: -kv[1][0])[:8]
    print("MISSING" + SEP + (near[0] if near else "") + SEP
          + ", ".join(f"{n} ({s}%)" for n, (s, _) in top))


if __name__ == "__main__":
    main()
