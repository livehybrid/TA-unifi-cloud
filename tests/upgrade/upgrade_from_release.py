"""
Upgrade from the latest GitHub release to this build, on the running Splunk.

Not collected by `pytest tests/` (the file name does not start with test_):
CI runs it on its own, last, because it swaps the add-on under Splunk and
restarts it twice.

  1. Install the release tarball over the app directory (local/ and
     metadata/local.meta kept, as an upgrade keeps them) and restart.
  2. With the released code, through the release's own REST handlers: create a
     Cloud account (its API key is the stored secret), set the Logging tab to
     DEBUG, create a UniFi Network input with a non-default resource list and a
     Site Manager hosts input, and let each run once against the mock. Then
     disable both inputs.
  3. Install this build the same way and restart. Enable the same two inputs
     (nothing is re-entered) and let them run again.

The new code must then use everything the release left: the account and its
stored key (the mock answers 401 to any other key, which the add-on indexes
as an auth_error status, so a full, exact set of events after the upgrade
proves the stored key was read), the inputs' names and fields, and the
logging level. Every oracle is outside the add-on: raw configs/conf-* and
storage/passwords over REST, the mock's own fixture tables and the index.

Environment: UPGRADE_FROM (a release tarball) or GITHUB_REPOSITORY and
GITHUB_TOKEN (the latest release's tarball is downloaded); NEW_BUILD (this
build's app directory: in CI an untouched unpack of the shipped dist tarball,
default output/TA-unifi-cloud after a local ucc-gen build).
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

import pytest

import release_skip

from conftest import CONTAINER, EXPECTED_MODULAR_INPUTS

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir, "mock"))
import unifi_mock as mock  # noqa: E402

APP = "TA-unifi-cloud"
NS = f"/servicesNS/nobody/{APP}"
ACCOUNT = "upg_cloud"
ACCOUNT_HANDLER = f"{NS}/ta_unifi_cloud_account"
ACCOUNT_CONF = f"{NS}/configs/conf-ta_unifi_cloud_account/{ACCOUNT}"
LOGGING_HANDLER = f"{NS}/ta_unifi_cloud_settings/logging"
LOGGING_CONF = f"{NS}/configs/conf-ta_unifi_cloud_settings/logging"
REALM = f"__REST_CREDENTIAL__#{APP}#configs/conf-ta_unifi_cloud_account"
APP_DIR = f"/opt/splunk/etc/apps/{APP}"
MOCK_URL = os.environ.get("UNIFI_MOCK_URL", "https://mock:8443")
ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), os.pardir, os.pardir))
NEW_BUILD = os.path.abspath(os.environ.get("NEW_BUILD", os.path.join(ROOT, "output", APP)))
INDEX = "main"

NET, HOSTS = "upg_net", "upg_hosts"
# A non-default resource list, so a release field the new code dropped or renamed shows.
RESOURCES = "sites,devices,clients"
INPUTS = [("unifi_network", {"name": NET, "account": ACCOUNT, "resources": RESOURCES, "index": INDEX,
                             "interval": "3600"}),
          ("unifi_collect_hosts", {"name": HOSTS, "account": ACCOUNT, "index": INDEX, "interval": "3600"})]
SOURCETYPES = {"sites": "unifi:network:site", "devices": "unifi:network:device", "clients": "unifi:network:client"}


def _expected_net():
    """Events per sourcetype a correct collector indexes for RESOURCES, from the mock's tables."""
    exp = mock.expected_counts(list(mock.CONSOLES))
    return {SOURCETYPES[r]: exp[r] for r in RESOURCES.split(",") if exp[r]}


EXPECTED_NET = _expected_net()
EXPECTED_HOSTS = {"unifi:cloud:hosts": len(mock.CONSOLES)}


def _docker(*args, user="root", timeout=600):
    p = subprocess.run(["docker", "exec", "-u", user, CONTAINER, *args], capture_output=True, text=True,
                       timeout=timeout)
    return p.returncode, p.stdout + p.stderr


def _release_tarball(workdir):
    local = os.environ.get("UPGRADE_FROM")
    if local:
        return local
    repo, token = os.environ.get("GITHUB_REPOSITORY"), os.environ.get("GITHUB_TOKEN")
    if not repo:
        pytest.fail("set UPGRADE_FROM, or GITHUB_REPOSITORY (and GITHUB_TOKEN) to fetch the latest release")
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "ta-upgrade-test"}
    if token:
        headers["Authorization"] = "Bearer " + token
    url = f"https://api.github.com/repos/{repo}/releases/latest"
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=60) as r:
            release = json.loads(r.read())
    except urllib.error.HTTPError:
        # A job token without contents scope; a public repo's releases need none.
        headers.pop("Authorization", None)
        with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=60) as r:
            release = json.loads(r.read())
    assets = [a for a in release["assets"] if a["name"].startswith(APP + "-") and a["name"].endswith(".tar.gz")]
    assert assets, f"release {release.get('tag_name')} has no {APP} tarball"
    path = os.path.join(workdir, assets[0]["name"])

    # The asset API answers with a redirect to a signed download URL, which
    # must be fetched without the token (urllib would forward it).
    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):
            return None

    req = urllib.request.Request(assets[0]["url"], headers={**headers, "Accept": "application/octet-stream"})
    try:
        with urllib.request.build_opener(_NoRedirect).open(req, timeout=300) as r:
            data = r.read()
    except urllib.error.HTTPError as e:
        if e.code not in (301, 302, 303, 307, 308):
            raise
        with urllib.request.urlopen(e.headers["Location"], timeout=300) as r:
            data = r.read()
    with open(path, "wb") as f:
        f.write(data)
    return path


def _extract(tarball, workdir):
    dest = os.path.join(workdir, "release")
    os.makedirs(dest)
    with tarfile.open(tarball) as t:
        for m in t.getmembers():
            assert not (m.name.startswith("/") or ".." in m.name.split("/")), f"unsafe member {m.name}"
        t.extractall(dest)
    app = os.path.join(dest, APP)
    assert os.path.isfile(os.path.join(app, "default", "app.conf")), f"{tarball} holds no {APP}/default/app.conf"
    return app


def _version(app_dir):
    """[launcher] version from an app directory's default/app.conf."""
    section = None
    for line in open(os.path.join(app_dir, "default", "app.conf")):
        line = line.strip()
        if line.startswith("["):
            section = line
        elif section == "[launcher]" and line.replace(" ", "").startswith("version="):
            return line.split("=", 1)[1].strip()
    raise AssertionError(f"no [launcher] version in {app_dir}")


def _wait_ready(splunk, timeout=600):
    """Three management API answers in a row, then this add-on's input kinds registered."""
    deadline, good = time.time() + timeout, 0
    while time.time() < deadline and good < 3:
        try:
            st, _ = splunk.request("GET", "/services/server/info", params={"output_mode": "json"})
            good = good + 1 if st == 200 else 0
        except Exception:
            good = 0
        time.sleep(5)
    assert good >= 3, "Splunk did not come back after the restart"
    while time.time() < deadline:
        try:
            names = {e["name"] for e in splunk.entries("/services/data/modular-inputs")}
            if all(k in names for k in EXPECTED_MODULAR_INPUTS):
                return
        except Exception:  # transient while splunkd introspects the app
            pass
        time.sleep(3)
    raise AssertionError("the add-on's modular inputs did not register after the restart")


def install(splunk, app_dir):
    """Replace the add-on with app_dir as an upgrade does (local/ and
    metadata/local.meta kept), restart Splunk and wait for it."""
    rc, out = _docker("sh", "-c", "rm -r -f /tmp/upgrade-src && mkdir -p /tmp/upgrade-src")
    assert rc == 0, out
    p = subprocess.run(["docker", "cp", app_dir, f"{CONTAINER}:/tmp/upgrade-src/{APP}"], capture_output=True,
                       text=True, timeout=300)
    assert p.returncode == 0, p.stderr
    script = f"""
set -e
cd {APP_DIR}
find . -mindepth 1 -maxdepth 1 ! -name local ! -name metadata -exec rm -r {{}} +
find metadata -mindepth 1 ! -name local.meta -exec rm -r {{}} + 2>/dev/null || true
cp -R /tmp/upgrade-src/{APP}/. .
chown -R splunk:splunk .
chmod -R a+rwX .
"""
    rc, out = _docker("sh", "-c", script)
    assert rc == 0, f"installing {app_dir} failed: {out[-2000:]}"
    rc, out = _docker("/opt/splunk/bin/splunk", "restart", "--accept-license", "--answer-yes", "--no-prompt",
                      user="splunk", timeout=900)
    assert rc == 0, f"splunk restart failed: {out[-2000:]}"
    _wait_ready(splunk)
    st, body = splunk.request("GET", f"/services/apps/local/{APP}", params={"output_mode": "json"})
    assert st == 200, f"{APP} not installed after the swap: {st} {body[:300]}"
    return json.loads(body)["entry"][0]["content"].get("version")


def _counts(splunk, kind, name, since):
    rows = splunk.search(f'search index={INDEX} source="{kind}://{name}" | stats count by sourcetype',
                         earliest=str(int(since)), latest="+1h")
    return {r["sourcetype"]: int(r["count"]) for r in rows}


def _states(splunk, since):
    rows = splunk.search(f'search index={INDEX} source="unifi_network://{NET}" sourcetype=unifi:network:status '
                         '| spath state | stats count by state', earliest=str(int(since)), latest="+1h")
    return {r["state"]: int(r["count"]) for r in rows}


def _data(c):
    return {k: v for k, v in c.items() if k != "unifi:network:status"}


def _wait(cond, timeout=300, step=8, settle=2):
    """Poll cond() until it is truthy for `settle` reads in a row; return the last value."""
    deadline, good, value = time.time() + timeout, 0, None
    while time.time() < deadline:
        value = cond()
        good = good + 1 if value else 0
        if good >= settle:
            return value
        time.sleep(step)
    return value


def _run_once(splunk, create=False):
    """Create through the add-on's input handlers (creation runs them, interval 3600),
    or enable the existing stanzas; wait for both to index everything; disable them.
    Returns the start time and what each indexed since."""
    started = time.time() - 2
    for kind, data in INPUTS:
        if create:
            st, body = splunk.request("POST", f"{NS}/ta_unifi_cloud_{kind}", data=data)
            assert st in (200, 201), f"create {kind}/{data['name']} -> {st}: {body[:300]}"
            # Created enabled, which runs it now; enable only if the handler left it disabled
            # (enabling a running input again would run it twice and double the counts).
            disabled = _conf(splunk, f"{NS}/data/inputs/{kind}/{data['name']}").get("disabled")
            if disabled not in (True, "1", "true"):
                continue
        st, body = splunk.request("POST", f"{NS}/data/inputs/{kind}/{data['name']}/enable")
        assert st == 200, f"enable {kind}/{data['name']} -> {st}: {body[:300]}"

    def done():
        net = _counts(splunk, "unifi_network", NET, started)
        hosts = _counts(splunk, "unifi_collect_hosts", HOSTS, started)
        statuses = net.get("unifi:network:status", 0)
        # Finished either way: every console reported and the hosts input wrote, or the
        # network input was refused outright (one status event, no data).
        finished = (statuses >= len(mock.CONSOLES) and hosts) or (statuses and not _data(net))
        return (net, hosts) if finished else None

    _wait(done, timeout=300)
    time.sleep(10)
    for kind, data in INPUTS:
        splunk.request("POST", f"{NS}/data/inputs/{kind}/{data['name']}/disable")
    return {"since": started,
            "net": _counts(splunk, "unifi_network", NET, started),
            "hosts": _counts(splunk, "unifi_collect_hosts", HOSTS, started),
            "states": _states(splunk, started)}


SEP = "``splunk_cred_sep``"  # solnlib's CredentialManager stores a secret in chunks: <user>``splunk_cred_sep``<n>


def _secret(splunk):
    """(found, holds the release's key) for the account's entries in storage/passwords,
    plus the (realm, username) pairs seen under the realm for diagnostics (no secrets)."""
    mine, seen = [], []
    for e in splunk.entries(f"{NS}/storage/passwords"):
        c = e["content"]
        if c.get("realm") != REALM:
            continue
        user = c.get("username") or ""
        seen.append(user)
        if user == ACCOUNT or user.startswith(ACCOUNT + SEP):
            mine.append(c.get("clear_password") or "")
    return bool(mine), mock.GOOD_KEY in "".join(mine), sorted(seen)


def _conf(splunk, path):
    st, body = splunk.request("GET", path, params={"output_mode": "json"})
    if st != 200:
        return {"status": st}
    entries = json.loads(body).get("entry", [])
    return entries[0]["content"] if entries else {}


def _stanza(kind, name):
    return urllib.parse.quote(f"{kind}://{name}", safe="")


def _log(splunk, since):
    """The inputs' own log lines since `since` (waits for both files to reach _internal)."""
    def lines():
        hits = splunk.search(f'search index=_internal (source=*ta-unifi-cloud_{NET}.log* OR '
                             f'source=*ta-unifi-cloud_{HOSTS}.log*) | head 40 | table _raw source',
                             earliest=str(int(since)), latest="+1h", count=40)
        text = "\n".join("  {} {}".format(h.get("source", ""), h.get("_raw", "")[:300]) for h in hits)
        return text if f"_{NET}.log" in text and f"_{HOSTS}.log" in text else None

    return _wait(lines, timeout=90, step=5, settle=1) or "(no lines from either input's log file)"


@pytest.fixture(scope="module")
def upgrade(splunk):
    release_skip.skip_if_build_is_release()  # this build IS the latest release: nothing to upgrade from
    assert os.path.isfile(os.path.join(NEW_BUILD, "default", "app.conf")), f"no build at {NEW_BUILD}"
    work = tempfile.mkdtemp(prefix="upgrade_")
    release_dir = _extract(_release_tarball(work), work)
    out = {"release_version": _version(release_dir), "new_version": _version(NEW_BUILD)}
    try:
        # 1-2: the release, configured through its own handlers.
        out["installed_release"] = install(splunk, release_dir)
        st, body = splunk.request("POST", ACCOUNT_HANDLER, data={
            "name": ACCOUNT, "connection_type": "cloud", "api_key": mock.GOOD_KEY, "url": MOCK_URL,
            "verify_ssl": "0"})
        assert st in (200, 201), f"create the account with the release -> {st}: {body[:400]}"
        st, body = splunk.request("POST", LOGGING_HANDLER, data={"loglevel": "DEBUG"})
        assert st == 200, f"set the Logging tab with the release -> {st}: {body[:400]}"
        out["release_run"] = _run_once(splunk, create=True)
        out["release_secret"] = _secret(splunk)
        out["release_log"] = _log(splunk, out["release_run"]["since"])

        # 3: this build over it.
        out["installed_new"] = install(splunk, NEW_BUILD)
        out["account_conf"] = _conf(splunk, ACCOUNT_CONF)
        out["account_handler"] = _conf(splunk, f"{ACCOUNT_HANDLER}/{ACCOUNT}")
        out["logging_conf"] = _conf(splunk, LOGGING_CONF)
        out["logging_handler"] = _conf(splunk, LOGGING_HANDLER)
        out["new_secret"] = _secret(splunk)
        out["inputs"] = {kind: _conf(splunk, f"{NS}/configs/conf-inputs/{_stanza(kind, data['name'])}")
                         for kind, data in INPUTS}
        out["new_run"] = _run_once(splunk)
        out["new_log"] = _log(splunk, out["new_run"]["since"])
        yield out
    finally:
        for kind, data in INPUTS:
            splunk.request("POST", f"{NS}/data/inputs/{kind}/{data['name']}/disable")
            splunk.request("DELETE", f"{NS}/data/inputs/{kind}/{data['name']}")
        splunk.request("POST", LOGGING_HANDLER, data={"loglevel": "INFO"})
        splunk.request("DELETE", f"{ACCOUNT_HANDLER}/{ACCOUNT}")
        if _version(NEW_BUILD) != (out.get("installed_new") or ""):
            install(splunk, NEW_BUILD)  # never leave the release installed


def _diag(u):
    keep = ("release_version", "new_version", "installed_release", "installed_new", "release_run", "new_run",
            "release_secret", "new_secret", "inputs", "logging_conf")
    return ("\n" + json.dumps({k: u.get(k) for k in keep}, indent=1, default=str)
            + f"\nexpected network {EXPECTED_NET} hosts {EXPECTED_HOSTS}"
            + f"\nrelease log:\n{u.get('release_log', '')}\nnew log:\n{u.get('new_log', '')}")


def test_each_version_was_really_installed(upgrade):
    assert upgrade["installed_release"] == upgrade["release_version"], _diag(upgrade)
    assert upgrade["installed_new"] == upgrade["new_version"], _diag(upgrade)
    assert upgrade["release_version"] != upgrade["new_version"], "release and build have the same version"


def test_the_release_collected_with_the_key_it_stored(upgrade):
    # Precondition for everything below: the release really ran, with the key.
    run = upgrade["release_run"]
    assert _data(run["net"]) == EXPECTED_NET, _diag(upgrade)
    assert run["hosts"] == EXPECTED_HOSTS, _diag(upgrade)
    assert "auth_error" not in run["states"] and run["states"].get("ok"), _diag(upgrade)
    assert upgrade["release_secret"][:2] == (True, True), "the release stored no secret for the account" + _diag(upgrade)


def test_the_stored_key_survives(upgrade):
    assert upgrade["new_secret"][:2] == (True, True), (
        "the account's key is no longer in storage/passwords after the upgrade" + _diag(upgrade))
    stored = upgrade["account_conf"].get("api_key")
    assert stored and mock.GOOD_KEY not in stored, f"api_key in the conf file is {stored!r}, want it masked"


def test_the_account_keeps_its_fields(upgrade):
    conf = upgrade["account_conf"]
    assert (conf.get("connection_type"), conf.get("url"), conf.get("verify_ssl")) == ("cloud", MOCK_URL, "0"), conf
    handler = upgrade["account_handler"]
    assert handler.get("connection_type") == "cloud" and handler.get("url") == MOCK_URL, (
        f"the new account handler reads {handler}")
    assert mock.GOOD_KEY not in json.dumps(handler), "the new account handler returns the key in clear"


def test_the_logging_level_survives(upgrade):
    assert upgrade["logging_conf"].get("loglevel") == "DEBUG", upgrade["logging_conf"]
    assert upgrade["logging_handler"].get("loglevel") == "DEBUG", upgrade["logging_handler"]


def test_inputs_kept_their_names_and_fields(upgrade):
    net = upgrade["inputs"]["unifi_network"]
    hosts = upgrade["inputs"]["unifi_collect_hosts"]
    assert (net.get("account"), net.get("resources"), net.get("interval")) == (ACCOUNT, RESOURCES, "3600"), net
    assert (hosts.get("account"), hosts.get("interval")) == (ACCOUNT, "3600"), hosts


def test_new_code_collects_with_the_key_the_release_stored(upgrade):
    run = upgrade["new_run"]
    assert "auth_error" not in run["states"], "the upgraded input was refused: the stored key was not read" + _diag(upgrade)
    assert _data(run["net"]) == EXPECTED_NET, _diag(upgrade)
    assert run["hosts"] == EXPECTED_HOSTS, _diag(upgrade)


def test_new_code_logs_to_the_same_files(upgrade):
    assert f"ta-unifi-cloud_{NET}.log" in upgrade["new_log"], _diag(upgrade)
    assert f"ta-unifi-cloud_{HOSTS}.log" in upgrade["new_log"], _diag(upgrade)
