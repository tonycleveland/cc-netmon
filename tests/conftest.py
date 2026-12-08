"""Shared test setup. Runs on any OS: nothing here needs a Pi, root or the network.

The app reads its config and database location from CCMON_CONF / CCMON_DATA when it is
imported, so they point at a throwaway folder before any ccmon module loads.
"""
import os
import shutil
import sys
import tempfile

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FIXTURES = os.path.join(ROOT, "tests", "fixtures")
TMP = tempfile.mkdtemp(prefix="ccmon-test-")
shutil.copy(os.path.join(ROOT, "etc", "ccmon.conf"), os.path.join(TMP, "ccmon.conf"))
os.environ["CCMON_DATA"] = TMP
os.environ["CCMON_CONF"] = os.path.join(TMP, "ccmon.conf")
for k in ("CCMON_SIM", "CCMON_NOW", "CCMON_UNIT"):
    os.environ.pop(k, None)
sys.path.insert(0, os.path.join(ROOT, "ccmon"))

import common  # noqa: E402  (after the environment above)

TABLES = ("pings", "events", "speedtests", "dns", "wifi", "devices", "backhaul", "dhcp",
          "leases", "arp", "meta")


def fixture_text(name):
    with open(os.path.join(FIXTURES, name), encoding="utf-8") as f:
        return f.read()


@pytest.fixture
def fx():
    """fx("ip4-addr.txt") -> the saved command output."""
    return fixture_text


@pytest.fixture
def db():
    """An empty database (the one the app modules use)."""
    con = common.connect()
    for t in TABLES:
        con.execute(f"DELETE FROM {t}")
    con.commit()
    yield con
    con.close()


class Clock:
    """Stands in for the `time` module inside one app module: time() is whatever the
    test sets, sleep() just moves it on."""
    def __init__(self, t=1_800_000_000.0):
        self.t = t

    def time(self):
        return self.t

    def sleep(self, s):
        self.t += s

    def __getattr__(self, name):  # strftime, localtime... from the real module
        import time
        return getattr(time, name)


@pytest.fixture
def clock():
    return Clock()


class Alerts(list):
    """Collects alerter.send() calls instead of sending them."""
    def send(self, title, body, priority="default", tags="warning"):
        self.append({"title": title, "body": body, "priority": priority})

    def titles(self):
        return [a["title"] for a in self]


@pytest.fixture
def alerts():
    return Alerts()


@pytest.fixture
def sysfs(tmp_path, monkeypatch):
    """A fake /sys/class/net. sysfs("eth0", operstate="up", speed="1000", duplex="full")."""
    monkeypatch.setattr(common, "SYS_NET", str(tmp_path))

    def make(iface, **files):
        d = tmp_path / iface
        d.mkdir(exist_ok=True)
        for k, v in files.items():
            (d / k).write_text(f"{v}\n")
    return make
