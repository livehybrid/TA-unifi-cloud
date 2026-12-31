#!/usr/bin/env bash
# Weekly check of the add-on's local-console collector against a real console.
# No Splunk, no Docker, no CI runner: run it by hand or from cron on a machine
# that can reach the console.
#
#   UNIFI_LOCAL_URL=https://<console> UNIFI_LOCAL_API_KEY=<key> \
#       bash tools/weekly_local_check.sh <40-character commit sha>
#
# It clones livehybrid/TA-unifi-cloud at exactly that commit into a temporary
# directory, installs the hash-pinned packages in tools/weekly_requirements.txt
# (requests and its dependencies, nothing else) into a throwaway virtualenv and runs
# tests/live/live_local.py --counts-only: every resource collected or reported
# unsupported, sites/devices/clients/networks non-empty, and page size 5 giving
# the same record ids as page size 200. The temporary directory is removed on
# exit.
#
# The key is read from the environment only, never from a file or an argument.
# Output is counts and resource names only, never a value from the console.
#
# Environment:
#   UNIFI_LOCAL_URL      required, https://<console address>
#   UNIFI_LOCAL_API_KEY  required, a UniFi Network API key. This script only reads,
#                        but the key's own rights are set on the console: create a
#                        view-only key for it. A key made by an owner account has
#                        full owner rights, far more than this check needs.
#   UNIFI_LOCAL_VERIFY   optional, 1 to verify TLS (default 0: self-signed)
#   AIOS_SCRATCH/TMPDIR  optional, where the temporary directory goes
#
# Exit status: 0 all checks hold; 1 a check failed (mismatch); 2 usage or
# environment; 3 the clone or install failed.
set -euo pipefail
set +x

REPO_URL="https://github.com/livehybrid/TA-unifi-cloud.git"

say() { printf '{"weekly_local_check": "%s"}\n' "$1"; }

commit="${1:-}"
if [[ ! "$commit" =~ ^[0-9a-f]{40}$ ]]; then
    say "usage: weekly_local_check.sh <40-character commit sha>"
    exit 2
fi
if [[ -z "${UNIFI_LOCAL_URL:-}" || -z "${UNIFI_LOCAL_API_KEY:-}" ]]; then
    say "UNIFI_LOCAL_URL and UNIFI_LOCAL_API_KEY must be set in the environment"
    exit 2
fi
export UNIFI_LOCAL_URL UNIFI_LOCAL_API_KEY
export UNIFI_LOCAL_VERIFY="${UNIFI_LOCAL_VERIFY:-0}"

work="$(mktemp -d "${AIOS_SCRATCH:-${TMPDIR:-/tmp}}/unifi-weekly.XXXXXX")"
cleanup() { rm -r -- "$work"; }
trap cleanup EXIT

if ! git clone -q --filter=blob:none "$REPO_URL" "$work/repo" >/dev/null 2>&1 ||
   ! git -C "$work/repo" -c advice.detachedHead=false checkout -q "$commit" >/dev/null 2>&1; then
    say "cannot clone or check out the commit"
    exit 3
fi
if [[ "$(git -C "$work/repo" rev-parse HEAD)" != "$commit" ]]; then
    say "checked-out commit differs from the one asked for"
    exit 3
fi
if ! python3 -m venv "$work/venv" >/dev/null 2>&1 ||
   ! "$work/venv/bin/pip" install -q --disable-pip-version-check --no-input --require-hashes \
        --no-deps --only-binary :all: -r "$work/repo/tools/weekly_requirements.txt" >/dev/null 2>&1; then
    say "cannot create the virtualenv or install requests"
    exit 3
fi

printf '{"weekly_local_check": "commit %s"}\n' "$commit"
# -I: ignore PYTHON* variables and the user site; -B: no bytecode. stderr is
# dropped: live_local.py prints its own error summary and never a traceback.
set +e
"$work/venv/bin/python" -I -B "$work/repo/tests/live/live_local.py" --counts-only 2>/dev/null
rc=$?
set -e
if [[ $rc -ne 0 ]]; then
    say "MISMATCH (exit $rc)"
    exit 1
fi
say "ok"
