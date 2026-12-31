# Recorded local-console replies

Each `*.json` file here is a set of replies from a UniFi console's Network
Integration API, keyed by request (path under `/proxy/network/integration`,
plus query). `tests/unit/test_local_console_replay.py` feeds them to the
add-on's local-console collector (`package/bin/unifi_client.py`, the code
`tests/live/live_local.py` runs) and checks the events it produces.

## What is synthetic

**Every file here today is SYNTHETIC** (`"synthetic": true` inside the file).
No value in them came from a real console. They were written by hand from the repo's
mock (`tests/mock/unifi_mock.py`) and the API shapes the collector reads:

| File | What it holds |
|------|---------------|
| `synthetic_two_sites.json` | two sites; 4 devices, one of them (mid-list) without statistics (404); 7 clients (two pages of 5); 3 networks; Wi-Fi on site A only (site B answers 404); no zone-based firewall (400 `api.firewall.zone-based-firewall-not-configured`). Replies for page sizes 200 and 5. |
| `synthetic_auth_error.json` | the console refuses the key (401) on the first request. |
| `synthetic_zone_firewall.json` | one site with the zone-based firewall on: 2 zones, 6 policies (two pages of 5, one with a traffic-matching-list filter); statistics with per-radio interfaces; Wi-Fi tied to a network and to devices; no clients. The shapes follow a real console's replies, captured privately on 31 Dec 2026 and not committed; every value is invented. |

So they prove the collector handles these shapes, not that a real console
still sends them. Field names, error codes and enum values (`state`,
`type`, `management`, `statusName`) are the mock's guesses at the real API and
may differ. Values, times included, already use the fake forms the capture tool writes.

## Capturing real replies (node-home)

`tools/capture_local_console.py` calls the same read-only endpoints the
collector calls (GET only, page sizes 200 and 5), then replaces every IP and
MAC address, UUID, name, hostname, SSID, site and network name and serial with
a stable fake. Every time (ISO 8601, and epoch numbers under time keys) is
replaced with a made-up one in January 2000, keeping the originals' order,
because real times show when things in a home come and go. Firewall policies
are cut to the first 6 per site (two pages at size 5), so the whole rule set is
not published. Models, firmware versions and enumerations are kept; a device
still named after its model is not a leak. It never stores the key or the console address. It checks the
result again with an independent scan and **writes nothing** (exit 3) if
anything still looks real. It prints counts only.

On a machine on the console's network, from a clone of this repository at
the commit you were asked to use, with the key in the environment (never in
a file or on the command line):

```bash
export UNIFI_LOCAL_URL="https://<console address>"
export UNIFI_LOCAL_API_KEY="<UniFi Network API key>"   # e.g. from 1Password via `op read`
python3 -m pip install --user "requests>=2.34.2"       # if not already present
python3 tools/capture_local_console.py --out tests/fixtures/local_console/home_$(date +%Y%m%d).json
```

Exit 0 and `"written": true` means the file is ready. Exit 3 means a scrub
check still matched: report the printed counts, not the file (none was
written). Before sending a file back, look through it once by eye.

A captured file is replayed by `test_fixture_replays_completely` and checked by
`test_fixture_holds_nothing_private` automatically. Tests with hand-written
expected values for it are a separate, later change.

## Weekly check (node-home, hpelite)

`tools/weekly_local_check.sh <commit>` clones this repository at that commit,
runs `tests/live/live_local.py --counts-only` against the console (no Splunk)
and exits non-zero on any mismatch. See the header of that script.
