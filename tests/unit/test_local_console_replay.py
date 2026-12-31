"""The local-console collector against recorded console replies.

This is the code path tests/live/live_local.py runs against a real console
(unifi_client.network_targets("local", ...) then collect_console for every
resource), fed instead from tests/fixtures/local_console/*.json. Each fixture
maps a request (path under /proxy/network/integration, plus its query) to the
console's reply. A request the fixture does not hold fails the test, and
every recorded reply must be asked for.

Expected events below are written out by hand from the fixture files; none is
computed through the add-on's parsing. See tests/fixtures/local_console/README.md
for what is synthetic.
"""
from __future__ import annotations

import glob
import json
import os
import sys
import urllib.parse

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
FIXTURES = os.path.join(ROOT, "tests", "fixtures", "local_console")
sys.path.insert(0, os.path.join(ROOT, "package", "bin"))
sys.path.insert(0, os.path.join(ROOT, "tools"))

import unifi_client as uc  # noqa: E402
import capture_local_console as capture  # noqa: E402

CONSOLE = "https://console.invalid"
BASE = CONSOLE + "/proxy/network/integration"
KEY = "replay-key-not-secret"


def uuid(n):
    return "00000000-0000-4000-8000-%012x" % n


SITE_A, SITE_B = uuid(1), uuid(2)


# ---- replay ------------------------------------------------------------------

class Reply(object):
    def __init__(self, status, body):
        self.status_code = status
        self._body = body
        self.headers = {}

    def json(self):
        if self._body is None:
            raise ValueError("no JSON")
        return self._body


class ReplaySession(object):
    """Stands in for requests.Session: answers from the fixture, records asks."""

    def __init__(self, replies):
        self.replies = replies
        self.headers = {}
        self.asked = []
        self.unmatched = []

    def get(self, url, params=None, timeout=None, verify=None):
        assert url.startswith(BASE), "request outside the console's integration API"
        key = url[len(BASE):]
        if params:
            key += "?" + urllib.parse.urlencode(sorted(params.items()))
        self.asked.append(key)
        if key not in self.replies:
            self.unmatched.append(key)
            raise AssertionError("no recorded reply for %s" % key)
        r = self.replies[key]
        return Reply(r["status"], r["body"])


def load(name):
    with open(os.path.join(FIXTURES, name), encoding="utf-8") as fh:
        return json.load(fh)


def run(monkeypatch, fixture, page_limit=uc.PAGE_LIMIT):
    """Collect every resource the way live_local.py does; (events, statuses, session)."""
    session = ReplaySession(fixture["replies"])
    monkeypatch.setattr(uc.requests, "Session", lambda: session)
    events, statuses = {}, []
    for cid, client in uc.network_targets("local", KEY, CONSOLE, False, page_limit=page_limit):
        for sourcetype, rec in uc.collect_console(client, list(uc.RESOURCES), cid, "local"):
            if sourcetype == "status":
                statuses.append(rec)
            else:
                events.setdefault(sourcetype, []).append(rec)
    return events, statuses, session


# ---- synthetic_two_sites.json, by hand ---------------------------------------

def test_two_sites_event_counts_per_sourcetype(monkeypatch):
    events, _, _ = run(monkeypatch, load("synthetic_two_sites.json"))
    assert {st: len(v) for st, v in events.items()} == {
        "unifi:network:site": 2,
        "unifi:network:device": 4,               # 3 on site A, 1 on site B
        "unifi:network:device:statistics": 3,    # device ...066 answers 404
        "unifi:network:client": 7,               # all on site A, none on B
        "unifi:network:network": 3,              # 2 on A, 1 on B
        "unifi:network:wifi": 1,                 # site B answers 404
    }


def test_two_sites_status_event(monkeypatch):
    _, statuses, _ = run(monkeypatch, load("synthetic_two_sites.json"))
    assert statuses == [{
        "connection_type": "local",
        "state": "ok",
        "sites": 2,
        "resources": {"sites": 2, "devices": 4, "device_statistics": 3, "clients": 7,
                      "networks": 3, "wifi_broadcasts": 1, "firewall_zones": 0,
                      "firewall_policies": 0},
        "unsupported": ["firewall_zones", "firewall_policies"],
        "errors": {},
    }]


def test_two_sites_site_events(monkeypatch):
    events, _, _ = run(monkeypatch, load("synthetic_two_sites.json"))
    assert events["unifi:network:site"] == [
        {"id": SITE_A, "internalReference": "name-0001", "name": "name-0002",
         "unifi_connection": "local", "unifi_site_id": SITE_A, "unifi_site_name": "name-0002"},
        {"id": SITE_B, "internalReference": "name-0003", "name": "name-0004",
         "unifi_connection": "local", "unifi_site_id": SITE_B, "unifi_site_name": "name-0004"},
    ]


def test_two_sites_device_event_carries_api_fields_and_site(monkeypatch):
    events, _, _ = run(monkeypatch, load("synthetic_two_sites.json"))
    by_id = {e["id"]: e for e in events["unifi:network:device"]}
    assert by_id[uuid(0x68)] == {
        "id": uuid(0x68), "macAddress": "02:fa:ce:00:00:04", "ipAddress": "198.18.0.4",
        "name": "name-0013", "model": "U6-Lite", "state": "ONLINE", "supported": True,
        "firmwareVersion": "4.1.4", "firmwareUpdatable": False, "features": ["accessPoint"],
        "interfaces": ["radios"],
        "unifi_connection": "local", "unifi_site_id": SITE_B, "unifi_site_name": "name-0004",
    }
    assert sorted(by_id) == [uuid(0x65), uuid(0x66), uuid(0x67), uuid(0x68)]
    assert [by_id[i]["unifi_site_id"] for i in (uuid(0x65), uuid(0x66), uuid(0x67))] == [SITE_A] * 3


def test_two_sites_statistics_events(monkeypatch):
    # Device ...066, second of three on site A, answers 404: it is skipped and
    # the device after it is still collected.
    events, _, _ = run(monkeypatch, load("synthetic_two_sites.json"))
    stats = events["unifi:network:device:statistics"]
    assert [s["unifi_device_id"] for s in stats] == [uuid(0x65), uuid(0x67), uuid(0x68)]
    assert stats[1] == {
        "uptimeSec": 259217, "lastHeartbeatAt": "2000-01-30T09:00:03Z",
        "nextHeartbeatAt": "2000-01-30T09:00:33Z", "loadAverage1Min": 0.3,
        "loadAverage5Min": 0.2, "loadAverage15Min": 0.3, "cpuUtilizationPct": 13.0,
        "memoryUtilizationPct": 43.5, "uplink": {"txRateBps": 3000, "rxRateBps": 6000},
        "unifi_connection": "local", "unifi_site_id": SITE_A, "unifi_site_name": "name-0002",
        "unifi_device_id": uuid(0x67), "unifi_device_name": "name-0012",
        "unifi_device_model": "USW-Lite-8-PoE",
    }
    assert [(s["unifi_device_name"], s["unifi_device_model"], s["unifi_site_name"]) for s in stats] == [
        ("name-0010", "UCG-Ultra", "name-0002"),
        ("name-0012", "USW-Lite-8-PoE", "name-0002"),
        ("name-0013", "U6-Lite", "name-0004"),
    ]


def test_two_sites_clients_span_two_pages_of_five(monkeypatch):
    events, _, session = run(monkeypatch, load("synthetic_two_sites.json"), page_limit=5)
    clients = events["unifi:network:client"]
    assert [c["id"] for c in clients] == [uuid(n) for n in range(0xc9, 0xd0)]
    assert [c["name"] for c in clients] == ["name-%04d" % n for n in range(21, 28)]
    assert clients[6] == {
        "type": "WIRELESS", "id": uuid(0xcf), "name": "name-0027",
        "connectedAt": "2000-01-01T08:07:00Z", "ipAddress": "198.18.0.107",
        "macAddress": "02:fa:ce:00:00:6b", "uplinkDeviceId": uuid(0x66),
        "access": {"type": "DEFAULT"},
        "unifi_connection": "local", "unifi_site_id": SITE_A, "unifi_site_name": "name-0002",
    }
    assert "/v1/sites/%s/clients?limit=5&offset=5" % SITE_A in session.asked


def test_two_sites_networks_and_wifi(monkeypatch):
    events, _, _ = run(monkeypatch, load("synthetic_two_sites.json"))
    nets = events["unifi:network:network"]
    assert [(n["name"], n["vlanId"], n["default"], n["unifi_site_id"]) for n in nets] == [
        ("name-0030", 1, True, SITE_A), ("name-0031", 20, False, SITE_A), ("name-0032", 1, True, SITE_B)]
    (wifi,) = events["unifi:network:wifi"]
    assert (wifi["id"], wifi["name"], wifi["securityConfiguration"], wifi["unifi_site_id"]) == (
        uuid(0x190), "name-0040", {"type": "WPA2_PERSONAL"}, SITE_A)


def test_two_sites_same_events_at_both_page_sizes(monkeypatch):
    big, _, _ = run(monkeypatch, load("synthetic_two_sites.json"), page_limit=200)
    small, _, _ = run(monkeypatch, load("synthetic_two_sites.json"), page_limit=5)
    assert big == small


def test_key_is_sent_in_the_header(monkeypatch):
    # ReplaySession has no post/put/delete: a write would fail every test here.
    _, _, session = run(monkeypatch, load("synthetic_two_sites.json"))
    assert session.headers.get("X-API-KEY") == KEY


# ---- synthetic_auth_error.json -----------------------------------------------

def test_auth_error_yields_only_a_status(monkeypatch):
    events, statuses, session = run(monkeypatch, load("synthetic_auth_error.json"))
    assert events == {}
    assert statuses == [{
        "connection_type": "local", "state": "auth_error", "resources": {}, "unsupported": [],
        "errors": {}, "sites": 0, "http_status": 401,
        "error_code": "api.authentication.missing-credentials",
    }]
    assert session.asked == ["/v1/sites?limit=200&offset=0"]


# ---- every fixture, including ones captured later ----------------------------

ALL = sorted(os.path.basename(p) for p in glob.glob(os.path.join(FIXTURES, "*.json")))


def test_fixtures_present():
    assert {"synthetic_two_sites.json", "synthetic_auth_error.json"} <= set(ALL)


@pytest.mark.parametrize("name", ALL)
def test_fixture_replays_completely(monkeypatch, name):
    fixture = load(name)
    assert fixture["format"] == 1
    assert isinstance(fixture["synthetic"], bool)
    asked = set()
    for limit in fixture["page_limits"]:
        _, statuses, session = run(monkeypatch, fixture, page_limit=limit)
        assert session.unmatched == []
        assert len(statuses) == 1
        asked |= set(session.asked)
    # Every recorded reply is one the collector asks for: a fixture and the
    # collector that disagree about endpoints fail here.
    assert sorted(set(fixture["replies"]) - asked) == []


@pytest.mark.parametrize("name", ALL)
def test_fixture_holds_nothing_private(name):
    # The capture tool's own check, run on what is committed: a hand edit that
    # puts back a real-looking address, id or name fails here.
    assert capture.find_leaks(load(name)) == {}
