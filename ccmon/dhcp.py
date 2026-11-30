"""Active DHCP server check: send one DHCPDISCOVER, collect the OFFERs that answer it.

Why it's hand-built: the Pi's own DHCP client (NetworkManager) already owns UDP
port 68, so a normal socket can't listen for the replies. Instead we use a raw
packet socket on one interface with a kernel filter that only passes UDP
packets to port 68 (the DHCP client port), and we keep only replies carrying
our own random transaction ID. Nothing else is read or stored. This is a
probe-and-reply check like ping or arp-scan, not packet capture.

The DISCOVER uses the Pi's real MAC, so a server just offers the address the
Pi already has. We never send a REQUEST, so no lease is taken.
Linux only; needs root (the probe service runs as root).
"""
import ctypes
import os
import select
import socket
import struct
import time

ETH_P_IP = 0x0800
SO_ATTACH_FILTER = 26
MAGIC = b"\x63\x82\x53\x63"

# Classic BPF: IPv4, UDP, not a fragment, destination port 68. Everything else is
# dropped in the kernel and never reaches this process.
BPF = [
    (0x28, 0, 0, 12),       # ldh [12]            ethertype
    (0x15, 0, 8, 0x0800),   # jeq IPv4 else drop
    (0x30, 0, 0, 23),       # ldb [23]            IP protocol
    (0x15, 0, 6, 17),       # jeq UDP else drop
    (0x28, 0, 0, 20),       # ldh [20]            flags + fragment offset
    (0x45, 4, 0, 0x1FFF),   # jset fragment -> drop
    (0xB1, 0, 0, 14),       # ldxb 4*([14]&0xf)   IP header length
    (0x48, 0, 0, 16),       # ldh [x+16]          UDP destination port
    (0x15, 0, 1, 68),       # jeq 68 else drop
    (0x06, 0, 0, 0x40000),  # accept
    (0x06, 0, 0, 0),        # drop
]


def _csum(data):
    if len(data) % 2:
        data += b"\0"
    s = sum(struct.unpack(f"!{len(data) // 2}H", data))
    s = (s >> 16) + (s & 0xFFFF)
    s += s >> 16
    return ~s & 0xFFFF


def build_discover(hw, xid):
    """Ethernet frame holding a broadcast DHCPDISCOVER from MAC `hw` (6 bytes)."""
    opts = bytes([53, 1, 1,                 # DHCP message type: DISCOVER
                  55, 5, 1, 3, 6, 51, 54,   # ask for: subnet, router, DNS, lease time, server ID
                  255])
    bootp = struct.pack("!BBBB4sHH4s4s4s4s16s64s128s", 1, 1, 6, 0, xid, 0, 0x8000,
                        b"\0" * 4, b"\0" * 4, b"\0" * 4, b"\0" * 4, hw + b"\0" * 10,
                        b"\0" * 64, b"\0" * 128) + MAGIC + opts
    bootp += b"\0" * max(0, 300 - len(bootp))   # minimum BOOTP size some servers expect
    udp = struct.pack("!HHHH", 68, 67, 8 + len(bootp), 0) + bootp   # UDP checksum optional on IPv4
    ip = struct.pack("!BBHHHBBH4s4s", 0x45, 0, 20 + len(udp), 0, 0, 64, 17, 0,
                     b"\0" * 4, b"\xff" * 4)
    ip = ip[:10] + struct.pack("!H", _csum(ip)) + ip[12:]
    return b"\xff" * 6 + hw + struct.pack("!H", ETH_P_IP) + ip + udp


def _ip(b):
    return socket.inet_ntoa(b) if len(b) == 4 else None


def parse_offer(frame, xid, hw):
    """Return a dict for a DHCPOFFER answering our DISCOVER, else None."""
    if len(frame) < 14 + 20 + 8 + 240 or frame[12:14] != b"\x08\x00":
        return None
    ip = frame[14:]
    ihl = (ip[0] & 0x0F) * 4
    if ip[9] != 17:
        return None
    udp = ip[ihl:]
    if struct.unpack("!H", udp[2:4])[0] != 68:
        return None
    b = udp[8:]
    if len(b) < 240 or b[0] != 2 or b[4:8] != xid or b[28:34] != hw or b[236:240] != MAGIC:
        return None
    opts, i = {}, 240
    while i < len(b) and b[i] != 255:
        if b[i] == 0:
            i += 1
            continue
        if i + 1 >= len(b):
            break
        code, n = b[i], b[i + 1]
        opts[code] = b[i + 2:i + 2 + n]
        i += 2 + n
    if opts.get(53) != b"\x02":    # only OFFERs
        return None
    dns = opts.get(6, b"")
    return {
        "server": _ip(opts.get(54, b"")) or _ip(ip[12:16]),
        "server_mac": ":".join(f"{x:02x}" for x in frame[6:12]),
        "offered_ip": _ip(b[16:20]),
        "router": _ip(opts.get(3, b"")[:4]),
        "dns": ",".join(_ip(dns[k:k + 4]) for k in range(0, len(dns) - 3, 4)),
        "lease_s": struct.unpack("!I", opts[51])[0] if len(opts.get(51, b"")) == 4 else None,
    }


def _attach_filter(s):
    prog = b"".join(struct.pack("HBBI", *ins) for ins in BPF)
    buf = ctypes.create_string_buffer(prog)
    fprog = struct.pack("HL", len(BPF), ctypes.addressof(buf))
    s.setsockopt(socket.SOL_SOCKET, SO_ATTACH_FILTER, fprog)


def discover(iface, wait=4.0):
    """Send one DISCOVER on `iface`; return a list of offers (one per server), each
    with `ms` = time from sending to that server's first offer."""
    mac = open(f"/sys/class/net/{iface}/address").read().strip()
    hw = bytes.fromhex(mac.replace(":", ""))
    xid = os.urandom(4)
    # protocol 0 = receive nothing until bind, so the filter is in place first
    s = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, 0)
    try:
        try:
            _attach_filter(s)
        except OSError:
            pass  # still safe: parse_offer drops anything that isn't our offer
        s.bind((iface, ETH_P_IP))
        t0 = time.time()
        s.send(build_discover(hw, xid))
        offers = {}
        while True:
            left = t0 + wait - time.time()
            if left <= 0 or not select.select([s], [], [], left)[0]:
                break
            o = parse_offer(s.recv(2048), xid, hw)
            if o and o["server"] not in offers:
                o["ms"] = (time.time() - t0) * 1000
                offers[o["server"]] = o
        return list(offers.values())
    finally:
        s.close()
