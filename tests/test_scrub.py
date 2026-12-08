"""tools/scrub_capture.py: real Pi output must lose MACs, network names, the home's IPv6
range and public IP before it's committed, and still parse the same way afterwards."""
import os
import sys

import common
import probe
import wifiscan
from conftest import ROOT, fixture_text

sys.path.insert(0, os.path.join(ROOT, "tools"))
import scrub_capture  # noqa: E402


def test_macs_replaced_consistently_case_kept():
    sc = scrub_capture.Scrubber()
    a = sc.text("arping.txt", fixture_text("arping-two-macs.txt"))
    b = sc.text("ip-neigh.txt", fixture_text("ip-neigh.txt"))
    assert "AA:BB:CC" not in a and "aa:bb:cc" not in b
    assert "[02:00:00:00:00:01]" in a and "[02:00:00:00:00:02]" in a     # upper stays upper
    assert "lladdr 02:00:00:00:00:01" in b                            # same MAC, same stand-in
    assert probe.parse_arping(a)[0] == ["02:00:00:00:00:01", "02:00:00:00:00:02"]


def test_home_ipv6_range_replaced_but_still_public():
    out = scrub_capture.scrub_text("ip6-addr.eth0.txt", fixture_text("ip6-addr.txt"))
    assert "2601:47:4000:ab" not in out
    assert common.parse_ipv6_ranges(out) == ["2600:1f00:aaaa:1::/64"]
    assert "fd5a:3c1e:9b2f:1::20" in out                            # private: kept


def test_ipv6_ping_targets_kept():
    out = scrub_capture.scrub_text("ping6.txt", fixture_text("ping6.txt"))
    assert "2606:4700:4700::1111" in out and "2601:47:4000:ab" not in out


def test_wifi_names_replaced():
    sc = scrub_capture.Scrubber()
    link = sc.text("iw-link.wlan0.txt", fixture_text("iw-link.txt"))
    scan = sc.text("nmcli-wifi-list.txt", fixture_text("nmcli-wifi-list.txt"))
    assert "TestNet" not in link + scan and "Neighbor" not in scan
    assert common.parse_iw_link(link)["ssid"] == "Network-1"
    nets = wifiscan.parse(scan)
    assert nets["Network-1"] == (82, "WPA2")                         # same name, same stand-in
    assert len(nets) == 5


def test_speed_test_client_details_removed():
    out = scrub_capture.scrub_text("librespeed.json", fixture_text("librespeed.json"))
    assert "203.0.113.10" not in out
    assert probe.parse_librespeed(out)[:2] == (721.84, 39.07)
    out = scrub_capture.scrub_text("speedtest-cli.json", fixture_text("speedtest-cli.json"))
    assert "Example ISP" in out                                     # the server's sponsor stays
    assert '"isp": ""' in out


def test_public_ipv4_replaced_private_and_targets_kept():
    s = "from 192.168.4.20 to 1.1.1.1 via 73.12.34.56 and 8.8.8.8\n"
    out = scrub_capture.scrub_text("ping4.txt", s)
    assert out == "from 192.168.4.20 to 1.1.1.1 via 203.0.113.1 and 8.8.8.8\n"


def test_dhcp_domain_replaced():
    s = fixture_text("nmcli-dhcp4.txt") + "DHCP4.OPTION[13]:domain_name = hsd1.pa.example-isp.net\n"
    out = scrub_capture.scrub_text("nmcli-dhcp4.eth0.txt", s)
    assert "example-isp" not in out and probe.parse_dhcp4_lease(out)["ip"] == "192.168.4.20"


def test_archive_scrubbed_into_fixture_folder(tmp_path, monkeypatch, capsys):
    import tarfile
    pi = tmp_path / "pi"
    pi.mkdir()
    (pi / "iw-link.wlan0.txt").write_text(fixture_text("iw-link.txt"))
    (pi / "ip6-addr.eth0.txt").write_text(fixture_text("ip6-addr.txt"))
    tgz = tmp_path / "ccmon-capture-test.tgz"
    with tarfile.open(tgz, "w:gz") as t:
        t.add(pi, arcname="pi")
    dest = tmp_path / "out"
    monkeypatch.setattr(scrub_capture, "DEST", str(dest))
    monkeypatch.setattr("sys.argv", ["scrub_capture.py", str(tgz)])
    scrub_capture.main()
    text = (dest / "iw-link.wlan0.txt").read_text() + (dest / "ip6-addr.eth0.txt").read_text()
    assert "TestNet" not in text and "aa:bb:cc" not in text and "2601:47" not in text
    assert "1 network names" in capsys.readouterr().out
