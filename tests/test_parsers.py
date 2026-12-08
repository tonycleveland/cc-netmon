"""Readers for command output. The samples in tests/fixtures/ follow each tool's real
format on Raspberry Pi OS (Trixie); tools/capture_fixtures.sh saves real ones from a Pi
into tests/fixtures/pi/, and test_captured_pi_output checks those parse too. If a tool
update changes its output, these fail here instead of a job quietly recording nothing."""
import glob
import os

import pytest

import common
import pinger
import probe
import wifikey
import wifiscan
from conftest import FIXTURES, fixture_text


# ------------------------------------------------------------------ ip / nmcli / iw
def test_ipv4(fx):
    assert common.parse_ipv4(fx("ip4-addr.txt")) == ("192.168.4.20", 24)
    assert common.parse_ipv4("") == (None, None)


def test_gateway(fx):
    assert common.parse_gateway(fx("ip4-route.txt")) == "192.168.4.1"
    assert common.parse_gateway("") is None


def test_ipv6_ranges_public_only(fx):
    # two addresses in one range (stable + temporary) count once; the private fd range doesn't
    assert common.parse_ipv6_ranges(fx("ip6-addr.txt")) == ["2601:47:4000:ab::/64"]
    assert common.parse_ipv6_ranges(fx("ip6-addr-private-only.txt")) == []
    assert common.parse_ipv6_ranges("") == []


def test_neigh_mac(fx):
    assert probe.parse_neigh_mac(fx("ip-neigh.txt")) == "aa:bb:cc:00:00:01"
    assert probe.parse_neigh_mac("192.168.4.1 dev eth0 FAILED") is None


def test_nmcli_dns(fx):
    assert probe.parse_nmcli_dns(fx("nmcli-dns.txt")) == "192.168.4.1,8.8.8.8"
    assert probe.parse_nmcli_dns("8.8.8.8\n192.168.4.1\n") == "192.168.4.1,8.8.8.8"
    assert probe.parse_nmcli_dns("") == ""


def test_iw_link(fx):
    w = common.parse_iw_link(fx("iw-link.txt"))
    assert w == {"bssid": "aa:bb:cc:00:00:02", "ssid": "TestNet", "signal": -52,
                 "freq": 5745.0, "tx": 390.0}
    assert set(common.parse_iw_link(fx("iw-link-down.txt")).values()) == {None}


def test_pinger_wifi_link_uses_same_reader(fx, monkeypatch):
    monkeypatch.setattr(pinger, "run", lambda cmd, timeout=30: (0, fx("iw-link.txt"), ""))
    assert pinger.wifi_link("wlan0") == ("aa:bb:cc:00:00:02", -52)
    monkeypatch.setattr(pinger, "run", lambda cmd, timeout=30: (1, "Not connected.", ""))
    assert pinger.wifi_link("wlan0") == ("?", None)


# ------------------------------------------------------------------ ping
def test_ping_lines_v4(fx):
    got = [pinger.parse_ping_line(l) for l in fx("ping4.txt").splitlines()]
    assert got == [None, (1796739700.123456, 12.3), (1796739701.124601, None),
                   (1796739702.125112, 13.0), (None, None)]


def test_ping_lines_v6(fx):
    got = [pinger.parse_ping_line(l) for l in fx("ping6.txt").splitlines()]
    assert got == [None, (1796739700.223456, 14.1), (1796739701.224601, None), (None, None)]


# ------------------------------------------------------------------ DNS, speed, iperf3
def test_dig(fx):
    assert probe.parse_dig(0, fx("dig-ok.txt")) == 23.0
    assert probe.parse_dig(0, fx("dig-servfail.txt")) is None  # answered, but not NOERROR
    assert probe.parse_dig(9, fx("dig-timeout.txt")) is None


def test_librespeed(fx):
    assert probe.parse_librespeed(fx("librespeed.json")) == (
        721.84, 39.07, 14.6, 1.42, "Example Server (Example City)")
    for bad in ("", "[]", "not json", '"text"'):
        with pytest.raises(ValueError):
            probe.parse_librespeed(bad)


def test_speedtest_cli(fx):
    down, up, png, jit, server = probe.parse_speedtest_cli(fx("speedtest-cli.json"))
    assert (round(down, 2), round(up, 2), png, jit, server) == (712.35, 38.91, 15.2, None,
                                                               "Example ISP")
    for bad in ("", "{}", "[1]"):
        with pytest.raises(ValueError):
            probe.parse_speedtest_cli(bad)


def test_iperf(fx):
    mbps, retr = probe.parse_iperf(0, fx("iperf3.json"), "")
    assert (round(mbps, 1), retr) == (640.1, 12)
    with pytest.raises(RuntimeError, match="Connection refused"):
        probe.parse_iperf(1, fx("iperf3-refused.json"), "")
    with pytest.raises(RuntimeError, match="iperf3 failed"):
        probe.parse_iperf(1, "", "")
    with pytest.raises(RuntimeError, match="boom"):
        probe.parse_iperf(1, "garbage", "boom\n")
    with pytest.raises(RuntimeError, match="missing"):
        probe.parse_iperf(0, "{}", "")


# ------------------------------------------------------------------ LAN, lease, ARP
def test_arp_scan(fx):
    assert probe.parse_arp_scan(fx("arp-scan.txt")) == [
        ("192.168.4.1", "aa:bb:cc:00:00:01", "Example Router Co."),
        ("192.168.4.23", "aa:bb:cc:00:00:23", "(Unknown: locally administered)"),
        ("192.168.4.40", "aa:bb:cc:00:00:40", "Example Phones Inc."),
        ("192.168.4.40", "aa:bb:cc:00:00:41", "Example Phones Inc."),
        ("192.168.4.51", "aa:bb:cc:00:00:51", "")]
    assert probe.parse_arp_scan("Interface: eth0, type: EN10MB\nStarting arp-scan\n") == []


def test_dhcp4_lease(fx):
    assert probe.parse_dhcp4_lease(fx("nmcli-dhcp4.txt")) == {
        "expiry": 1796825025.0, "lease_s": 86400.0, "server": "192.168.4.1",
        "ip": "192.168.4.20"}
    assert probe.parse_dhcp4_lease("") is None  # no lease (static address, or link down)


def test_arping(fx):
    assert probe.parse_arping(fx("arping.txt")) == (["aa:bb:cc:00:00:01"], 0.981)
    assert probe.parse_arping(fx("arping-two-macs.txt"))[0] == ["aa:bb:cc:00:00:01",
                                                                "aa:bb:cc:00:00:99"]
    assert probe.parse_arping(fx("arping-none.txt")) == ([], None)


# ------------------------------------------------------------------ Wi-Fi join helpers
def test_wifiscan_parse(fx):
    nets = wifiscan.parse(fx("nmcli-wifi-list.txt"))
    assert nets["TestNet"] == (82, "WPA2")          # strongest of two sightings
    assert nets["Office:5G"] == (55, "WPA2 802.1X")  # nmcli escapes ':' in names
    assert "" not in nets                           # hidden network, no name


@pytest.mark.parametrize("field,want", [("WPA2", "psk"), ("", "open"), ("--", "open"),
                                        ("WPA3", "sae"), ("WPA2 WPA3", "psk"),
                                        ("WPA2 802.1X", "enterprise"), ("WPA1 WPA2", "psk")])
def test_wifiscan_security(field, want):
    assert wifiscan.security(field) == want


def test_wifiscan_main(fx, monkeypatch, capsys):
    import io
    sep = wifiscan.SEP
    for ssid, want in (("TestNet", f"FOUND{sep}psk{sep}82"),
                       ("testnet", f"MISSING{sep}TestNet{sep}"),
                       ("Nowhere", f"MISSING{sep}{sep}")):
        monkeypatch.setattr("sys.argv", ["wifiscan.py", ssid])
        monkeypatch.setattr("sys.stdin", io.StringIO(fx("nmcli-wifi-list.txt")))
        wifiscan.main()
        assert capsys.readouterr().out.startswith(want)


def test_wifikey_sets_password_once(fx):
    text = wifikey.set_psk(fx("keyfile.nmconnection"), "correct horse")
    assert text.count("psk=") == 1
    sec = text.split("[wifi-security]")[1].split("[ipv4]")[0]
    assert "psk=correct horse" in sec and "key-mgmt=wpa-psk" in sec
    again = wifikey.set_psk(text, "new password")  # changing it replaces, never adds
    assert again.count("psk=") == 1 and "psk=new password" in again


def test_wifikey_escaping_and_missing_section():
    assert wifikey.keyfile_escape(r"a\b") == r"a\\b"
    assert wifikey.keyfile_escape(" lead") == r"\slead"
    assert wifikey.keyfile_escape("p=ss#;word") == "p=ss#;word"
    text = wifikey.set_psk("[connection]\nid=x\n", "12345678")
    assert text.endswith("[wifi-security]\npsk=12345678\n")


def test_wifikey_main_reads_password_from_stdin(tmp_path, monkeypatch, fx):
    import io
    f = tmp_path / "ccmon-wifi.nmconnection"
    f.write_text(fx("keyfile.nmconnection"))
    monkeypatch.setattr("sys.argv", ["wifikey.py", str(f)])
    monkeypatch.setattr("sys.stdin", io.StringIO("from stdin 123"))
    wifikey.main()
    assert "psk=from stdin 123" in f.read_text()


# ------------------------------------------------------------------ real Pi output
PARSERS = {  # captured file name prefix -> check that it reads as something sensible
    "ip4-addr": lambda t: common.parse_ipv4(t)[0] is not None,
    "ip4-route": lambda t: common.parse_gateway(t) is not None,
    "ip6-addr": lambda t: isinstance(common.parse_ipv6_ranges(t), list),
    "ip-neigh": lambda t: probe.parse_neigh_mac(t) is not None,
    "nmcli-dns": lambda t: probe.parse_nmcli_dns(t) != "",
    "iw-link": lambda t: common.parse_iw_link(t)["bssid"] is not None,
    "dig": lambda t: probe.parse_dig(0, t) is not None,
    "librespeed": lambda t: probe.parse_librespeed(t)[0] is not None,
    "speedtest-cli": lambda t: probe.parse_speedtest_cli(t)[0] is not None,
    "arp-scan": lambda t: len(probe.parse_arp_scan(t)) > 0,
    "nmcli-dhcp4": lambda t: probe.parse_dhcp4_lease(t) is not None,
    "arping": lambda t: probe.parse_arping(t)[1] is not None,
    "ping4": lambda t: any(pinger.parse_ping_line(l) for l in t.splitlines()),
    "ping6": lambda t: any(pinger.parse_ping_line(l) for l in t.splitlines()),
    "iperf3": lambda t: probe.parse_iperf(0, t, "")[0] > 0,
    "nmcli-wifi-list": lambda t: len(wifiscan.parse(t)) > 0,
}
CAPTURED = sorted(glob.glob(os.path.join(FIXTURES, "pi", "*")))


@pytest.mark.skipif(not CAPTURED, reason="no real Pi output saved yet (tools/capture_fixtures.sh)")
@pytest.mark.parametrize("path", CAPTURED, ids=os.path.basename)
def test_captured_pi_output(path):
    name = os.path.basename(path)
    check = next((f for p, f in PARSERS.items() if name.startswith(p + ".")), None)
    if check is None:
        pytest.skip(f"no check for {name}")
    assert check(fixture_text(os.path.join("pi", name))), f"{name} didn't parse"
