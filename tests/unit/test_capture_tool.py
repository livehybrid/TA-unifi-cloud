"""tools/capture_local_console.py against the synthetic mock's local console.

The mock's values stand in for a real console's private ones. They are
listed here straight from tests/mock/unifi_mock.py's generators, not read
back through the capture tool, and none may survive into the written fixture.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
sys.path.insert(0, os.path.join(ROOT, "package", "bin"))
sys.path.insert(0, os.path.join(ROOT, "tests", "mock"))
sys.path.insert(0, os.path.join(ROOT, "tools"))

import capture_local_console as capture  # noqa: E402
import unifi_mock as mock  # noqa: E402

# Private-looking values the mock's local console serves (tests/mock/unifi_mock.py).
MOCK_PRIVATE = [
    "Mock site-a1", "Mock site-a2",          # site names
    "Mock device 0", "Mock device 6",        # device names
    "mock-client-0", "mock-client-59",       # client names (hostnames on a real console)
    "Mock network 3",                        # network names
    "mock-ssid-2",                           # SSIDs
    "Mock zone 5", "Mock policy 56",
    "02:00:00:00:00:06",                     # a device MAC
    "02:00:00:00:04:1a",                     # a client MAC (1000 + 50)
    "198.51.100.7",                          # a device IP
    "203.0.113.60",                          # a client IP
]


@pytest.fixture(scope="module")
def console(tmp_path_factory):
    d = tmp_path_factory.mktemp("certs")
    cert, key = str(d / "cert.pem"), str(d / "key.pem")
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2",
                    "-subj", "/CN=localhost", "-keyout", key, "-out", cert],
                   check=True, capture_output=True)
    srv = mock.make_server(0, cert, key, host="127.0.0.1")
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield "https://127.0.0.1:%d" % srv.server_address[1]
    srv.shutdown()


@pytest.fixture
def env(monkeypatch, console):
    monkeypatch.setenv("UNIFI_LOCAL_URL", console)
    monkeypatch.setenv("UNIFI_LOCAL_API_KEY", mock.GOOD_KEY)
    monkeypatch.delenv("UNIFI_LOCAL_VERIFY", raising=False)


def test_capture_writes_a_scrubbed_fixture(env, tmp_path, capsys):
    out = tmp_path / "home.json"
    assert capture.main(["--out", str(out)]) == 0
    text = out.read_text(encoding="utf-8")
    for value in MOCK_PRIVATE + [mock.GOOD_KEY, "127.0.0.1"]:
        assert value not in text, "private value survived scrubbing"
    doc = json.loads(text)
    assert doc["synthetic"] is False and doc["format"] == 1
    # Scrubbed into the fake forms, not dropped: the replay needs the shapes.
    devices = doc["replies"]["/v1/sites/site-a1/devices?limit=200&offset=0"]["body"]["data"]
    assert len(devices) == 7
    assert all(d["macAddress"].startswith("02:fa:ce:") for d in devices)
    assert all(d["ipAddress"].startswith("198.18.") for d in devices)
    assert all(d["name"].startswith("name-") for d in devices)
    assert devices[0]["model"] == "MOCK-AP"              # not private: kept
    # Stable: the same original gets the same fake everywhere it appears.
    small = doc["replies"]["/v1/sites/site-a1/devices?limit=5&offset=0"]["body"]["data"]
    assert [d["name"] for d in small] == [d["name"] for d in devices[:5]]
    stdout = capsys.readouterr().out
    for value in MOCK_PRIVATE + [mock.GOOD_KEY, "127.0.0.1"]:
        assert value not in stdout
    summary = json.loads(stdout)
    assert summary["written"] is True and summary["leaks"] == {}
    assert summary["records"]["unifi:network:client"] == 65     # 60 + 5 on the mock's console A


def test_captured_fixture_replays_through_the_collector(env, tmp_path, monkeypatch):
    out = tmp_path / "home.json"
    assert capture.main(["--out", str(out)]) == 0
    import test_local_console_replay as replay
    doc = json.loads(out.read_text(encoding="utf-8"))
    for limit in doc["page_limits"]:
        events, statuses, session = replay.run(monkeypatch, doc, page_limit=limit)
        assert session.unmatched == []
        assert statuses[0]["state"] == "ok"
        assert len(events["unifi:network:client"]) == 65


def test_capture_refuses_when_scrubbing_misses_something(env, tmp_path, monkeypatch, capsys):
    # A scrubber that forgets MAC addresses: the independent check must catch
    # it and nothing may be written.
    monkeypatch.setattr(capture.Scrubber, "mac", lambda self, m: m.group(0))
    out = tmp_path / "home.json"
    assert capture.main(["--out", str(out)]) == 3
    assert not out.exists()
    stdout = capsys.readouterr().out
    summary = json.loads(stdout)
    assert summary["written"] is False and summary["leaks"].get("mac", 0) > 0
    assert "02:00:00" not in stdout


def test_capture_refuses_names_left_in_place(env, tmp_path, monkeypatch):
    monkeypatch.setattr(capture, "_name_key", lambda key: False)
    out = tmp_path / "home.json"
    assert capture.main(["--out", str(out)]) == 3
    assert not out.exists()


def test_capture_bad_key_prints_codes_only(env, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("UNIFI_LOCAL_API_KEY", "wrong-key-value")
    out = tmp_path / "home.json"
    assert capture.main(["--out", str(out)]) == 1
    assert not out.exists()
    stdout = capsys.readouterr().out
    assert "wrong-key-value" not in stdout and "127.0.0.1" not in stdout
    assert json.loads(stdout)["http_status"] == 401


@pytest.mark.parametrize("raw, kind", [
    ("a4:83:e7:12:34:56", "mac"), ("A4-83-E7-12-34-56", "mac"), ("192.168.1.20", "ipv4"),
    ("fe80::1c2b:3cff:fe4d:5e6f", "ipv6"), ("6f2a1b3c-1234-4abc-9def-0123456789ab", "uuid"),
])
def test_leak_check_spots_real_looking_values(raw, kind):
    doc = {"replies": {"/v1/x": {"status": 200, "body": {"data": [{"v": "seen " + raw}]}}}}
    assert capture.find_leaks(doc).get(kind, 0) == 1
    scrubbed, _ = capture.build({"/v1/x": {"status": 200, "body": {"data": [{"v": "seen " + raw}]}}})
    assert capture.find_leaks(scrubbed) == {}


def test_leak_check_spots_names_and_serials():
    doc = {"replies": {"/v1/x": {"status": 200, "body": {"data": [
        {"name": "Kitchen AP", "serialNumber": "F4E2C6A1B2C3", "statusName": "OK"}]}}}}
    assert capture.find_leaks(doc) == {"name": 2}


def test_build_scrubs_every_name_like_field():
    # Fields the mock does not serve but a real console may.
    raw = {"/v1/x": {"status": 200, "body": {"data": [{
        "ssid": "Smith Family 5G", "hostname": "williams-laptop", "displayName": "Garage cam",
        "description": "Loft switch", "siteName": "Home", "serialNumber": "F4E2C6A1B2C3",
        "hostId": "6f2a1b3c-1234-4abc-9def-0123456789ab", "fqdn": "nas.home.arpa",
        "statusName": "OK", "model": "U7-Pro"}]}}}
    doc, _ = build_and_check(raw)
    rec = doc["replies"]["/v1/x"]["body"]["data"][0]
    text = json.dumps(doc)
    for value in ("Smith Family", "williams-laptop", "Garage cam", "Loft switch", "Home",
                  "F4E2C6A1B2C3", "6f2a1b3c", "nas.home.arpa"):
        assert value not in text
    assert rec["serialNumber"] == "serial-0001"
    assert rec["hostId"] == "00000000-0000-4000-8000-000000000001"
    assert (rec["statusName"], rec["model"]) == ("OK", "U7-Pro")


def build_and_check(raw):
    doc, scrubber = capture.build(raw)
    assert capture.find_leaks(doc, originals=list(scrubber.fakes)) == {}
    return doc, scrubber


# ---- a device still named after its model ------------------------------------

def test_device_named_after_its_model_is_not_a_leak():
    # Two real devices kept UniFi's default name, which is their model. The
    # name is faked, the model is kept, and that must not stop the capture.
    raw = {"/v1/x": {"status": 200, "body": {"data": [
        {"name": "USW Flex Mini", "model": "USW Flex Mini", "macAddress": "a4:83:e7:12:34:56"}]}}}
    doc, _ = build_and_check(raw)
    rec = doc["replies"]["/v1/x"]["body"]["data"][0]
    assert rec["name"].startswith("name-") and rec["model"] == "USW Flex Mini"


def test_model_exception_covers_only_an_exact_model_value():
    def leaks(rec):
        doc = {"replies": {"/v1/x": {"status": 200, "body": {"data": [rec]}}}}
        return capture.find_leaks(doc, originals=["Kitchen AP"]).get("original_value", 0)
    assert leaks({"model": "Kitchen AP"}) == 0
    assert leaks({"model": "Kitchen AP 2"}) == 1       # more than the model: still a leak
    assert leaks({"state": "Kitchen AP"}) == 1         # any other field: still a leak


# ---- times -------------------------------------------------------------------

REAL_TIMES = ["2026-12-31T02:13:45Z", "2026-12-30T23:59:01.250Z", "2026-12-31T03:40:00+00:00"]


def test_times_are_replaced_in_order_and_checked():
    raw = {"/v1/x": {"status": 200, "body": {"data": [
        {"connectedAt": REAL_TIMES[0], "lastHeartbeatAt": REAL_TIMES[1], "updatedAt": REAL_TIMES[2],
         "lastSeen": 1798683225, "firstSeenMs": 1798683225000, "uptimeSec": 259217,
         "message": "seen at " + REAL_TIMES[0]}]}}}
    # The raw reply itself fails the check: 3 ISO fields, 1 in text, 2 epochs.
    assert capture.find_leaks({"replies": raw}).get("time") == 6
    doc, _ = build_and_check(raw)
    text = json.dumps(doc["replies"])
    for t in REAL_TIMES + ["2026-", "1798683225"]:
        assert t not in text
    rec = doc["replies"]["/v1/x"]["body"]["data"][0]
    # Order kept: 23:59 on the 30th first, then 02:13:45 (the epochs are that
    # same instant, so they get the same fake), then 03:40.
    assert rec["lastHeartbeatAt"] == "2000-01-01T00:00:00Z"
    assert rec["connectedAt"] == "2000-01-01T00:01:00Z"
    assert rec["message"] == "seen at 2000-01-01T00:01:00Z"
    assert rec["lastSeen"] == 946684860 and rec["firstSeenMs"] == 946684860000
    assert rec["updatedAt"] == "2000-01-01T00:02:00Z"
    assert rec["uptimeSec"] == 259217                  # a duration, not a time: kept


def test_capture_refuses_when_times_are_left_in_place(env, tmp_path, monkeypatch):
    monkeypatch.setattr(capture.Scrubber, "plan_times", lambda self, replies: None)
    out = tmp_path / "home.json"
    assert capture.main(["--out", str(out)]) == 3
    assert not out.exists()


# ---- firewall policies -------------------------------------------------------

def test_capture_keeps_only_the_first_firewall_policies(env, tmp_path, monkeypatch):
    out = tmp_path / "home.json"
    assert capture.main(["--out", str(out)]) == 0
    doc = json.loads(out.read_text(encoding="utf-8"))
    pages = {p: r for p, r in doc["replies"].items() if "/firewall/policies?" in p}
    big = pages["/v1/sites/site-a1/firewall/policies?limit=200&offset=0"]["body"]
    assert len(big["data"]) == 6 and big["totalCount"] == 6      # the mock serves 57
    assert sorted(p for p in pages if "site-a1" in p) == [
        "/v1/sites/site-a1/firewall/policies?limit=200&offset=0",
        "/v1/sites/site-a1/firewall/policies?limit=5&offset=0",
        "/v1/sites/site-a1/firewall/policies?limit=5&offset=5"]
    import test_local_console_replay as replay
    for limit in doc["page_limits"]:
        events, _, session = replay.run(monkeypatch, doc, page_limit=limit)
        assert session.unmatched == []
        assert len(events["unifi:network:firewall:policy"]) == 6 + 6   # mock site-a1 57 and site-a2 9, both cut to 6
