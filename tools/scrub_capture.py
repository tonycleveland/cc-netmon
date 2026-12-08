"""Scrub a capture from ccmon-capture (bin/ccmon-capture) into tests/fixtures/pi/.

    python tools/scrub_capture.py .sim/ccmon-capture-cc-netmon-1-20261208-1200.tgz

Replaced, consistently across all files (the same real value always gets the same stand-in):
  MAC addresses            -> 02:00:00:00:00:01, ...       (case kept)
  Wi-Fi network names      -> Network-1, ...
  the home's IPv6 ranges   -> 2600:1f00:aaaa:1::/64, ...   (still public, so the tests see IPv6)
  public IPv4 addresses    -> 203.0.113.1, ...              (DNS answers and well-known
                                                             targets like 1.1.1.1 are kept)
  speed-test client details (public IP, ISP, location) and DHCP domain names
Private LAN addresses (192.168.x, 10.x) stay: they identify nothing. Read the files
before committing anyway; scrub_text() is tested in tests/test_scrub.py.
"""
import ipaddress
import json
import os
import re
import sys
import tarfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEST = os.path.join(ROOT, "tests", "fixtures", "pi")
KEEP_V4 = {"1.1.1.1", "8.8.8.8", "1.0.0.1", "8.8.4.4", "9.9.9.9"}
KEEP_V6_NETS = [ipaddress.ip_network(n) for n in ("2606:4700:4700::/48", "2001:4860:4860::/48")]
MAC = re.compile(r"\b([0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}\b")
V6 = re.compile(r"(?<![0-9A-Za-z:])([0-9a-fA-F]{1,4}(?::[0-9a-fA-F]{0,4}){2,7})(?![0-9A-Za-z:])")
V4 = re.compile(r"(?<![\d.])(\d{1,3}(?:\.\d{1,3}){3})(?![\d.])")


class Scrubber:
    def __init__(self):
        self.macs, self.ssids, self.nets6, self.v4 = {}, {}, {}, {}

    def mac(self, m):
        real = m.group(0)
        key = real.lower().replace("-", ":")
        if key not in self.macs:
            self.macs[key] = f"02:00:00:00:00:{len(self.macs) + 1:02x}"
        fake = self.macs[key]
        return fake.upper() if real.isupper() else fake

    def ssid(self, name):
        if not name:
            return name
        return self.ssids.setdefault(name, f"Network-{len(self.ssids) + 1}")

    def v6(self, m):
        text = m.group(1)
        try:
            ip = ipaddress.ip_address(text)
        except ValueError:
            return text
        if not ip.is_global or any(ip in n for n in KEEP_V6_NETS):
            return text
        net = ipaddress.ip_network(f"{ip}/64", strict=False)
        if net not in self.nets6:
            self.nets6[net] = ipaddress.ip_network(f"2600:1f00:aaaa:{len(self.nets6) + 1:x}::/64")
        fake = self.nets6[net].network_address + (int(ip) & ((1 << 64) - 1))
        return str(fake)

    def ipv4(self, m, keep=()):
        text = m.group(1)
        try:
            ip = ipaddress.ip_address(text)
        except ValueError:
            return text
        if not ip.is_global or text in KEEP_V4 or text in keep:
            return text
        return self.v4.setdefault(text, f"203.0.113.{len(self.v4) + 1}")

    def text(self, name, s):
        s = MAC.sub(self.mac, s)
        s = V6.sub(self.v6, s)
        if name.startswith("iw-link"):
            s = re.sub(r"(SSID: )(.+)", lambda m: m.group(1) + self.ssid(m.group(2).strip()), s)
        if name.startswith("nmcli-wifi-list"):
            out = []
            for line in s.splitlines():
                parts = re.split(r"(?<!\\):", line, maxsplit=1)
                out.append(self.ssid(parts[0]) + (":" + parts[1] if len(parts) > 1 else "")
                           if parts[0] else line)
            s = "\n".join(out) + "\n"
        if name.startswith("nmcli-dhcp4"):
            s = re.sub(r"(domain_name|domain_search|host_name) = .*",
                       lambda m: f"{m.group(1)} = example.net" if m.group(1) != "host_name"
                       else m.group(0), s)
        if name.startswith("dig"):  # keep the answer records; scrub only who asked
            return s
        if name.endswith(".json"):
            s = self.json_text(s)
        return V4.sub(self.ipv4, s)

    def json_text(self, s):
        try:
            data = json.loads(s)
        except ValueError:
            return s
        for r in data if isinstance(data, list) else [data]:
            if isinstance(r, dict) and isinstance(r.get("client"), dict):
                r["client"] = {k: ("" if k not in ("country",) else v)
                               for k, v in r["client"].items()}
                r["client"]["ip"] = "203.0.113.200"
            if isinstance(r, dict) and isinstance(r.get("server"), dict):
                for k in ("lat", "lon", "d"):
                    r["server"].pop(k, None)
        return json.dumps(data, indent=1)


def scrub_text(name, s, scrubber=None):
    return (scrubber or Scrubber()).text(name, s)


def main():
    tgz = sys.argv[1]
    os.makedirs(DEST, exist_ok=True)
    sc = Scrubber()
    with tarfile.open(tgz) as t:
        for m in t.getmembers():
            if not m.isfile():
                continue
            name = os.path.basename(m.name)
            raw = t.extractfile(m).read().decode("utf-8", "replace")
            with open(os.path.join(DEST, name), "w", encoding="utf-8", newline="\n") as f:
                f.write(sc.text(name, raw))
            print(f"  {name}")
    print(f"Scrubbed into {DEST}: {len(sc.macs)} MACs, {len(sc.ssids)} network names, "
          f"{len(sc.nets6)} IPv6 ranges, {len(sc.v4)} public IPv4 addresses replaced.")
    print("Read them before committing. Then: python -m pytest tests/test_parsers.py")


if __name__ == "__main__":
    main()
