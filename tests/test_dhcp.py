"""DHCP check packets: what we send, and which replies we accept. Sending and receiving
on a raw socket needs a Pi (root, Linux); building and reading packets doesn't."""
import socket
import struct

import dhcp

HW = bytes.fromhex("aabbcc000020")
XID = b"\x12\x34\x56\x78"


def test_discover_is_a_broadcast_dhcp_discover():
    f = dhcp.build_discover(HW, XID)
    assert f[:6] == b"\xff" * 6 and f[6:12] == HW and f[12:14] == b"\x08\x00"
    ip, udp = f[14:34], f[34:42]
    assert ip[9] == 17 and ip[16:20] == b"\xff" * 4             # UDP to 255.255.255.255
    assert dhcp._csum(ip) == 0                                  # header checksum is right
    assert struct.unpack("!HH", udp[:4]) == (68, 67)
    bootp = f[42:]
    assert len(bootp) >= 300 and bootp[0] == 1 and bootp[4:8] == XID and bootp[28:34] == HW
    assert bootp[236:240] == dhcp.MAGIC and bootp[240:243] == bytes([53, 1, 1])  # DISCOVER
    assert bytes([53, 1, 3]) not in bootp                       # never a REQUEST


def reply(server="192.168.4.1", offered="192.168.4.20", xid=XID, hw=HW, msg=2, mac=b"\xaa\xbb\xcc\x00\x00\x01",
          lease=86400, dns=("192.168.4.1", "8.8.8.8"), dport=68, extra=b""):
    """An Ethernet frame holding a DHCP reply (OFFER by default) as a router sends it."""
    a = socket.inet_aton
    opts = (bytes([53, 1, msg]) + bytes([54, 4]) + a(server) + bytes([3, 4]) + a(server)
            + bytes([6, 4 * len(dns)]) + b"".join(a(d) for d in dns)
            + bytes([51, 4]) + struct.pack("!I", lease) + extra + b"\x00\x00" + bytes([255]))
    bootp = struct.pack("!BBBB4sHH4s4s4s4s16s64s128s", 2, 1, 6, 0, xid, 0, 0, b"\0" * 4,
                        a(offered), a(server), b"\0" * 4, hw + b"\0" * 10, b"\0" * 64,
                        b"\0" * 128) + dhcp.MAGIC + opts
    udp = struct.pack("!HHHH", 67, dport, 8 + len(bootp), 0) + bootp
    ip = struct.pack("!BBHHHBBH4s4s", 0x45, 0, 20 + len(udp), 0, 0, 64, 17, 0, a(server),
                     a("255.255.255.255"))
    return b"\xff" * 6 + mac + b"\x08\x00" + ip + udp


def test_offer_is_read():
    o = dhcp.parse_offer(reply(), XID, HW)
    assert o == {"server": "192.168.4.1", "server_mac": "aa:bb:cc:00:00:01",
                 "offered_ip": "192.168.4.20", "router": "192.168.4.1",
                 "dns": "192.168.4.1,8.8.8.8", "lease_s": 86400}


def test_second_server_offer_is_read_too():
    o = dhcp.parse_offer(reply(server="192.168.1.1", offered="192.168.1.50",
                               mac=b"\xaa\xbb\xcc\x00\x00\x99"), XID, HW)
    assert (o["server"], o["server_mac"]) == ("192.168.1.1", "aa:bb:cc:00:00:99")


def test_only_our_own_offers_are_kept():
    assert dhcp.parse_offer(reply(xid=b"\x00\x00\x00\x01"), XID, HW) is None   # someone else's
    assert dhcp.parse_offer(reply(hw=bytes(6)), XID, HW) is None              # other device
    assert dhcp.parse_offer(reply(msg=5), XID, HW) is None                     # ACK, not OFFER
    assert dhcp.parse_offer(reply(msg=6), XID, HW) is None                     # NAK
    assert dhcp.parse_offer(reply(dport=67), XID, HW) is None                  # not to a client


def test_short_or_odd_frames_are_ignored():
    f = reply()
    assert dhcp.parse_offer(f[:100], XID, HW) is None                          # cut short
    assert dhcp.parse_offer(f[:12] + b"\x86\xdd" + f[14:], XID, HW) is None    # IPv6 frame
    assert dhcp.parse_offer(b"", XID, HW) is None
    # an option whose length runs off the end of the packet doesn't crash it
    o = dhcp.parse_offer(reply(extra=bytes([12, 200]) + b"host"), XID, HW)
    assert o is None or o["server"] == "192.168.4.1"


def test_missing_optional_fields():
    o = dhcp.parse_offer(reply(dns=(), lease=0), XID, HW)
    assert o["dns"] == "" and o["lease_s"] == 0


def test_kernel_filter_program_is_well_formed():
    # every jump lands inside the program, and it ends with accept / drop
    for i, (code, jt, jf, k) in enumerate(dhcp.BPF):
        assert i + 1 + jt < len(dhcp.BPF) and i + 1 + jf < len(dhcp.BPF) or code == 0x06
    assert dhcp.BPF[-2][0] == 0x06 and dhcp.BPF[-2][3] > 0 and dhcp.BPF[-1] == (0x06, 0, 0, 0)
