#!/usr/bin/env python3
"""Record a local UniFi console's replies, scrubbed, as a test fixture.

Calls exactly the read-only endpoints the add-on's collector calls (it runs
package/bin/unifi_client.collect_console against the console, at page sizes
200 and 5, as tests/live/live_local.py does), records every reply, then
replaces private values with stable fakes:

  API key and console host   never stored; checked absent
  IPv4/IPv6 addresses        198.18.x.y / 2001:db8::n
  MAC addresses              02:fa:ce:xx:xx:xx
  UUIDs (site, device ids)   00000000-0000-4000-8000-nnnnnnnnnnnn
  names, hostnames, SSIDs,   name-nnnn (any key containing "name", plus
  site and network names     ssid, hostname, description, note, label, ...)
  serial numbers             serial-nnnn
  host-like strings (a.b.c)  host-nnnn
  times (ISO 8601, and epoch  made up: 2000-01-01T00:00:00Z plus one minute per
  numbers under time keys)   distinct instant, in the originals' order

Firewall policies are cut to the first KEEP_POLICIES (enough for two pages at
page size 5), with totalCount made to match, so the fixture does not publish a
home's whole firewall rule set.

The same original always gets the same fake, in values and in request paths,
so the fixture replays exactly. Before writing, every string is checked
again: if any original value, the key, the console host or any address, id or
name not in fake form is still present, NOTHING is written and the exit
status is 3.

Output on stdout is counts only, never a value. Errors print as type, HTTP
status and API error code.

  UNIFI_LOCAL_URL=https://<console> UNIFI_LOCAL_API_KEY=<key> \\
      python3 tools/capture_local_console.py --out tests/fixtures/local_console/home_<yyyymmdd>.json

UNIFI_LOCAL_VERIFY=1 turns TLS verification on (default off: consoles ship a
self-signed certificate).
"""
from __future__ import annotations

import argparse
import datetime
import ipaddress
import json
import os
import re
import sys
import urllib.parse

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "package", "bin"))

import requests  # noqa: E402

import unifi_client as uc  # noqa: E402

PAGE_LIMITS = (uc.PAGE_LIMIT, 5)
FORMAT = 1

NAME_KEYS = {"ssid", "hostname", "description", "note", "notes", "label", "alias", "domain",
             "internalreference", "owner", "email", "username", "user", "comment", "fingerprint"}
# Enumerations whose key contains "name" but whose value is not a name.
NOT_NAME_KEYS = {"statusname"}
# API error codes look like host names (api.request.error) and the collector
# acts on them, so they keep their value; IPs and MACs in them are still faked.
NOT_HOST_KEYS = {"code", "statusname"}
# Values too generic to identify anyone, kept so the fixture stays realistic.
GENERIC = {"default"}
SERIAL_KEYS = {"serial", "serialnumber", "serialno", "hardwareid", "anonymousid", "sn"}

UUID_RE = re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b")
MAC_RE = re.compile(r"(?<![0-9A-Fa-f:])(?:[0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}(?![0-9A-Fa-f:])")
IPV4_RE = re.compile(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])")
IPV6_RE = re.compile(r"(?<![0-9A-Fa-f:])[0-9A-Fa-f]{0,4}(?::[0-9A-Fa-f]{0,4}){2,7}(?![0-9A-Fa-f:])")
HOST_RE = re.compile(r"(?<![\w.-])(?=[\w-]*[A-Za-z])[A-Za-z0-9][\w-]*(?:\.[\w-]+)+(?![\w.-])")
# 24-hex ids (classic controller API style), opaque but unique to a network
HEXID_RE = re.compile(r"\b[0-9a-f]{24}\b")

FAKE_UUID = re.compile(r"^00000000-0000-4000-8000-[0-9a-f]{12}$")
FAKE_MAC = re.compile(r"^02:fa:ce:[0-9a-f]{2}:[0-9a-f]{2}:[0-9a-f]{2}$")
FAKE_NAME = re.compile(r"^(name|serial|host)-\d{4,}$")
FAKE_V4 = ipaddress.ip_network("198.18.0.0/15")
FAKE_V6 = ipaddress.ip_network("2001:db8::/32")

# Times. Real ones show when things in a home come and go, so every one is
# replaced. The fakes keep the originals' order and sit in January 2000.
ISO_RE = re.compile(r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?\b")
FAKE_EPOCH = datetime.datetime(2000, 1, 1, tzinfo=datetime.timezone.utc)
FAKE_TIME_END = datetime.datetime(2000, 2, 1, tzinfo=datetime.timezone.utc)
TIME_WORDS = ("time", "timestamp", "date", "seen", "since")
# A device that still has UniFi's default name is named after its model, which
# is kept. The model value is not a leak of the (faked) name.
MODEL_KEYS = {"model", "shortname"}
KEEP_POLICIES = 6
POLICY_PATH = "/firewall/policies"


NAME_WORDS = ("name", "ssid", "host", "label", "note", "descr", "alias", "owner", "user", "mail",
              "domain", "reference", "comment")


def _name_key(key):
    k = (key or "").lower()
    return k not in NOT_NAME_KEYS and (k in NAME_KEYS or any(w in k for w in NAME_WORDS))


def _time_key(key):
    k = (key or "")
    return k.endswith("At") or any(w in k.lower() for w in TIME_WORDS)


def _epoch(v):
    """Seconds since 1970 for an int that looks like a timestamp (s or ms), else None."""
    if isinstance(v, bool) or not isinstance(v, int):
        return None
    if 10 ** 9 <= v < 10 ** 10:
        return v
    if 10 ** 12 <= v < 10 ** 13:
        return v // 1000
    return None


def _serial_key(key):
    k = (key or "").lower()
    return "serial" in k or k in SERIAL_KEYS


def _whole_id(v):
    """True for a value that is entirely a UUID, MAC or IP address."""
    return bool(UUID_RE.fullmatch(v) or MAC_RE.fullmatch(v) or _ip(v) is not None)


def _ip(text):
    try:
        return ipaddress.ip_address(text)
    except ValueError:
        return None


class Scrubber(object):
    """Replaces private values with stable fakes and remembers every original."""

    def __init__(self):
        self.fakes = {}      # original -> fake, one table so a value is faked once
        self.counts = {}     # category -> number of distinct originals
        self.times = {}      # original time (string or int) -> fake, set by plan_times

    def _fake(self, category, original, make):
        if original not in self.fakes:
            n = self.counts.get(category, 0) + 1
            self.counts[category] = n
            self.fakes[original] = make(n)
        return self.fakes[original]

    def uuid(self, m):
        v = m.group(0)
        if FAKE_UUID.match(v):
            return v
        return self._fake("uuid", v.lower(), lambda n: "00000000-0000-4000-8000-%012x" % n)

    def hexid(self, m):
        return self._fake("id", m.group(0), lambda n: "%024x" % n)

    def mac(self, m):
        v = m.group(0)
        if FAKE_MAC.match(v):
            return v
        return self._fake("mac", v.lower().replace("-", ":"),
                          lambda n: "02:fa:ce:%02x:%02x:%02x" % ((n >> 16) & 255, (n >> 8) & 255, n & 255))

    def ipv4(self, m):
        v = m.group(0)
        ip = _ip(v)
        if ip is None or ip in FAKE_V4:
            return v
        return self._fake("ip", v, lambda n: "198.18.%d.%d" % ((n >> 8) & 255, n & 255))

    def ipv6(self, m):
        v = m.group(0)
        ip = _ip(v)
        if ip is None or ip in FAKE_V6:
            return v
        return self._fake("ip", v.lower(), lambda n: "2001:db8::%x" % n)

    def host(self, m):
        if m.group(0).startswith("api."):
            return m.group(0)  # an API error code, also echoed in messages
        return self._fake("host", m.group(0).lower(), lambda n: "host-%04d" % n)

    def plan_times(self, replies):
        """Give every time in the replies a fake, in the originals' order."""
        found = {}
        for key, v in _values(replies):
            if isinstance(v, str):
                for m in ISO_RE.finditer(v):
                    t = _parse_iso(m.group(0))
                    if t is not None:
                        found[m.group(0)] = t
            elif _time_key(key) and _epoch(v) is not None:
                found[v] = datetime.datetime.fromtimestamp(_epoch(v), datetime.timezone.utc)
        # One fake per distinct instant, so the same moment written two ways
        # (ISO text and an epoch number) stays the same moment.
        rank = {t: n for n, t in enumerate(sorted(set(found.values())))}
        for orig, t in found.items():
            fake = FAKE_EPOCH + datetime.timedelta(minutes=rank[t])
            if isinstance(orig, int):
                secs = int(fake.timestamp())
                self.times[orig] = secs * 1000 if orig >= 10 ** 12 else secs
            else:
                self.times[orig] = fake.strftime("%Y-%m-%dT%H:%M:%SZ")
        if found:
            self.counts["time"] = len(found)

    def time(self, m):
        return self.times.get(m.group(0), m.group(0))

    def text(self, s, hosts=True):
        s = ISO_RE.sub(self.time, s)
        s = UUID_RE.sub(self.uuid, s)
        s = MAC_RE.sub(self.mac, s)
        s = IPV4_RE.sub(self.ipv4, s)
        s = IPV6_RE.sub(self.ipv6, s)
        s = HEXID_RE.sub(self.hexid, s)
        if hosts:
            s = HOST_RE.sub(self.host, s)
        return s

    def value(self, v, key=None):
        if isinstance(v, dict):
            return {k: self.value(x, k) for k, x in v.items()}
        if isinstance(v, list):
            return [self.value(x, key) for x in v]
        if isinstance(v, int) and v in self.times and _time_key(key):
            return self.times[v]
        if not isinstance(v, str) or v == "":
            return v
        if ISO_RE.fullmatch(v):
            return self.text(v, hosts=False)
        if _whole_id(v):
            return self.text(v)  # an id under a name-like key (hostId): fake it as an id
        if _serial_key(key):
            return v if FAKE_NAME.match(v) else self._fake("serial", v, lambda n: "serial-%04d" % n)
        if _name_key(key):
            if FAKE_NAME.match(v) or v in GENERIC:
                return v
            return self._fake("name", v, lambda n: "name-%04d" % n)
        return self.text(v, hosts=(key or "").lower() not in NOT_HOST_KEYS)

    def path(self, p):
        """A request path plus query: ids in it get the same fakes as in bodies."""
        return self.text(p, hosts=False)


def _private_key(key):
    """The leak check's own test for keys holding names or serials. Kept apart
    from _name_key/_serial_key on purpose, so a scrubber bug there cannot
    blind the check."""
    k = (key or "").lower()
    if k in NOT_NAME_KEYS:
        return False
    return any(w in k for w in ("name", "ssid", "host", "serial", "label", "note", "descr", "alias",
                                "owner", "user", "mail", "domain", "reference", "comment")) \
        or k in NAME_KEYS or k in SERIAL_KEYS


def _fake_ip(s):
    ip = _ip(s)
    return ip is not None and (ip in FAKE_V4 if ip.version == 4 else ip in FAKE_V6)


def _parse_iso(s):
    t = s.replace(" ", "T").replace("Z", "+00:00")
    if re.search(r"[+-]\d{4}$", t):
        t = t[:-2] + ":" + t[-2:]
    try:
        d = datetime.datetime.fromisoformat(t)
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=datetime.timezone.utc)


def _values(v, key=None):
    """(key, value) for every scalar in a JSON value."""
    if isinstance(v, dict):
        for k, x in v.items():
            for item in _values(x, k):
                yield item
    elif isinstance(v, list):
        for x in v:
            for item in _values(x, key):
                yield item
    else:
        yield key, v


def _strings(v, key=None):
    """(key, string) for every string in a JSON value."""
    if isinstance(v, dict):
        for k, x in v.items():
            for item in _strings(x, k):
                yield item
    elif isinstance(v, list):
        for x in v:
            for item in _strings(x, key):
                yield item
    elif isinstance(v, str):
        yield key, v


def find_leaks(doc, originals=(), secrets=()):
    """{check: count} of everything in a fixture's replies that is not in fake form.

    Independent of the Scrubber's bookkeeping: it re-reads every string (and
    every request path) and tests it against the FAKE forms, so a value the
    scrubber never noticed is caught too."""
    leaks = {}

    def hit(name):
        leaks[name] = leaks.get(name, 0) + 1

    replies = doc.get("replies") or {}
    pairs = list(_strings(replies)) + [(None, p) for p in replies]
    originals = [o for o in originals if len(o) >= 4]
    secrets = [s for s in secrets if s]
    for key, s in pairs:
        for o in originals:
            if o in s and not ((key or "").lower() in MODEL_KEYS and s == o):
                hit("original_value")
        for m in ISO_RE.finditer(s):
            t = _parse_iso(m.group(0))
            if t is not None and not (FAKE_EPOCH <= t < FAKE_TIME_END):
                hit("time")
        for sec in secrets:
            if sec in s:
                hit("secret")
        for m in UUID_RE.finditer(s):
            if not FAKE_UUID.match(m.group(0)):
                hit("uuid")
        for m in MAC_RE.finditer(s):
            if not FAKE_MAC.match(m.group(0)):
                hit("mac")
        for m in IPV4_RE.finditer(s):
            ip = _ip(m.group(0))
            if ip is not None and ip not in FAKE_V4:
                hit("ipv4")
        for m in IPV6_RE.finditer(s):
            ip = _ip(m.group(0))
            if ip is not None and ip not in FAKE_V6:
                hit("ipv6")
        if key is not None and s and _private_key(key) and not FAKE_NAME.match(s) and s not in GENERIC \
                and not (FAKE_UUID.match(s) or FAKE_MAC.match(s) or _fake_ip(s)):
            hit("name")
    for key, v in _values(replies):
        if _time_key(key) and _epoch(v) is not None and \
                not (FAKE_EPOCH.timestamp() <= _epoch(v) < FAKE_TIME_END.timestamp()):
            hit("time")
    return leaks


class RecordingSession(requests.Session):
    """requests.Session that keeps every reply, keyed by path and query."""

    def __init__(self, base_url):
        super(RecordingSession, self).__init__()
        self.base_url = base_url.rstrip("/")
        self.replies = {}

    def get(self, url, params=None, **kwargs):
        resp = super(RecordingSession, self).get(url, params=params, **kwargs)
        path = url[len(self.base_url):] if url.startswith(self.base_url) else url
        key = path + ("?" + urllib.parse.urlencode(sorted(params.items())) if params else "")
        try:
            body = resp.json()
        except ValueError:
            body = None
        # A retried request (429) keeps its final answer, which is what the
        # collector acted on.
        self.replies[key] = {"status": resp.status_code, "body": body}
        return resp


def capture(url, key, verify):
    base = uc.local_integration_base(url)
    session = RecordingSession(base)
    records = {}
    for limit in PAGE_LIMITS:
        client = uc.UnifiClient(base, key, verify=verify, page_limit=limit, session=session)
        for sourcetype, rec in uc.collect_console(client, list(uc.RESOURCES), None, "local"):
            if sourcetype == "status":
                if rec.get("state") != "ok":
                    raise uc.UnifiError(rec.get("http_status"), rec.get("error_code"), rec.get("state"))
                continue
            if limit == uc.PAGE_LIMIT:
                records[sourcetype] = records.get(sourcetype, 0) + 1
    return session.replies, records


def trim_policies(replies, keep=KEEP_POLICIES):
    """Cut every firewall-policy page to the first `keep` records, as if the
    console held only those. Pages past them are dropped, so a replay asks for
    exactly the pages kept."""
    out = {}
    for path, reply in replies.items():
        base, _, query = path.partition("?")
        body = reply.get("body")
        if not base.endswith(POLICY_PATH) or not isinstance(body, dict) or "data" not in body:
            out[path] = reply
            continue
        offset = int(dict(urllib.parse.parse_qsl(query)).get("offset", 0))
        if offset >= keep:
            continue
        body = dict(body)
        body["data"] = list(body.get("data") or [])[:keep - offset]
        if "count" in body:
            body["count"] = len(body["data"])
        if body.get("totalCount") is not None:
            body["totalCount"] = min(int(body["totalCount"]), keep)
        out[path] = dict(reply, body=body)
    return out


def build(replies):
    replies = trim_policies(replies)
    scrubber = Scrubber()
    scrubber.plan_times(replies)
    out = {}
    for path in sorted(replies):
        out[scrubber.path(path)] = scrubber.value(replies[path])
    doc = {"synthetic": False,
           "note": "Captured from a real console by tools/capture_local_console.py and scrubbed: "
                   "every name, address, id and serial is a stable fake.",
           "format": FORMAT, "captured": datetime.date.today().isoformat(),
           "page_limits": list(PAGE_LIMITS), "replies": out}
    return doc, scrubber


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--out", required=True, help="fixture file to write")
    a = ap.parse_args(argv)
    url = os.environ.get("UNIFI_LOCAL_URL")
    key = os.environ.get("UNIFI_LOCAL_API_KEY")
    if not url or not key:
        print(json.dumps({"error": "UNIFI_LOCAL_URL and UNIFI_LOCAL_API_KEY must be set"}))
        return 2
    verify = uc.is_true(os.environ.get("UNIFI_LOCAL_VERIFY"), default=False)
    try:
        replies, records = capture(url, key, verify)
        doc, scrubber = build(replies)
    except uc.UnifiError as exc:
        print(json.dumps({"error": type(exc).__name__, "kind": exc.kind, "http_status": exc.status,
                          "code": exc.code}))
        return 1
    except Exception as exc:  # never a traceback: it can carry payloads
        print(json.dumps({"error": type(exc).__name__}))
        return 1
    host = urllib.parse.urlsplit(uc.normalise_url(url)).hostname or ""
    leaks = find_leaks(doc, originals=list(scrubber.fakes), secrets=[key, host])
    summary = {"replies": len(doc["replies"]), "records": dict(sorted(records.items())),
               "replaced": dict(sorted(scrubber.counts.items())), "leaks": dict(sorted(leaks.items()))}
    if leaks:
        summary["written"] = False
        print(json.dumps(summary, indent=2, sort_keys=True))
        return 3
    with open(a.out, "w", encoding="utf-8") as fh:
        json.dump(doc, fh, indent=1)
        fh.write("\n")
    summary["written"] = True
    print(json.dumps(summary, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
