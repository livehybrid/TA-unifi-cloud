"""Guard: every CI job runs on a GitHub-hosted runner.

This repository is public. A job on a runner outside GitHub would run code
from this repository on that machine, so no workflow may ask for one. Until
30 Dec 2026 a `live-local` job did exactly that, on a runner inside William's
home network; it was removed and this test keeps it out.

For every file in .github/workflows the test fails on:
  * the text `self-hosted` anywhere outside a comment;
  * a `runs-on` that is not one plain GitHub-hosted label from HOSTED;
  * a `runs-on` list with more than one label, a `group:`/`labels:` mapping
    (runner groups), or any `${{ }}` expression, since an expression can
    resolve to any label at run time;
  * a reusable-workflow call that passes `runs-on` (or `runner`) in `with:`
    with any of the above.
"""
from __future__ import annotations

import os
import re

import pytest
import yaml

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
WORKFLOWS = os.path.join(ROOT, ".github", "workflows")

# GitHub-hosted runner labels (docs.github.com, "GitHub-hosted runners").
# Larger runners are not listed on purpose: they are named per organisation.
HOSTED = frozenset({
    "ubuntu-latest", "ubuntu-24.04", "ubuntu-22.04",
    "ubuntu-24.04-arm", "ubuntu-22.04-arm",
    "windows-latest", "windows-2025", "windows-2022", "windows-11-arm",
    "macos-latest", "macos-26", "macos-15", "macos-14", "macos-13",
    "macos-15-intel", "macos-13-xlarge", "macos-14-large",
})
RUNNER_INPUTS = ("runs-on", "runner", "runs_on")


def workflow_files():
    names = sorted(n for n in os.listdir(WORKFLOWS) if n.endswith((".yml", ".yaml")))
    return [os.path.join(WORKFLOWS, n) for n in names]


def runner_problems(value, where):
    """Problems with one runs-on value; [] when it is a single hosted label."""
    if isinstance(value, dict):
        return ["%s: runs-on is a mapping (runner group or labels): %r" % (where, value)]
    if isinstance(value, list):
        if len(value) != 1:
            return ["%s: runs-on lists %d labels, a hosted runner takes one: %r"
                    % (where, len(value), value)]
        value = value[0]
    if not isinstance(value, str):
        return ["%s: runs-on is %s, not a label" % (where, type(value).__name__)]
    if "${{" in value:
        return ["%s: runs-on is an expression, it could resolve to any runner: %r" % (where, value)]
    if value.strip() not in HOSTED:
        return ["%s: runs-on %r is not a GitHub-hosted label" % (where, value)]
    return []


def check_text(text, name="workflow"):
    """Every problem in one workflow's source; [] when it is clean."""
    problems = []
    for n, line in enumerate(text.splitlines(), 1):
        code = line.split("#", 1)[0] if not line.lstrip().startswith("#") else ""
        if "self-hosted" in code.lower():
            problems.append("%s:%d: mentions self-hosted" % (name, n))
    doc = yaml.safe_load(text) or {}
    jobs = doc.get("jobs") or {}
    if not isinstance(jobs, dict):
        return problems + ["%s: jobs is not a mapping" % name]
    for job_id, job in jobs.items():
        where = "%s: job %s" % (name, job_id)
        if not isinstance(job, dict):
            problems.append("%s is not a mapping" % where)
            continue
        if "runs-on" in job:
            problems += runner_problems(job["runs-on"], where)
        elif "uses" in job:
            for key in RUNNER_INPUTS:
                if key in (job.get("with") or {}):
                    problems += runner_problems(job["with"][key], "%s (with.%s)" % (where, key))
        else:
            problems.append("%s has neither runs-on nor uses" % where)
    return problems


# ---- the repository's workflows ---------------------------------------------

FILES = workflow_files()


def test_workflows_found():
    # A guard over an empty list passes for nothing: prove it sees the CI file.
    assert any(os.path.basename(f) == "build-test.yaml" for f in FILES), FILES


@pytest.mark.parametrize("path", FILES, ids=os.path.basename)
def test_runners_are_github_hosted(path):
    with open(path, encoding="utf-8") as fh:
        text = fh.read()
    assert check_text(text, os.path.basename(path)) == []


def test_every_job_was_inspected():
    # Count jobs straight from the YAML, not through check_text, so a checker
    # that silently skipped jobs could not pass this.
    jobs = 0
    for path in FILES:
        with open(path, encoding="utf-8") as fh:
            jobs += len((yaml.safe_load(fh) or {}).get("jobs") or {})
    runs_on = sum(len(re.findall(r"^\s+runs-on:", open(p, encoding="utf-8").read(), re.M))
                  for p in FILES)
    assert jobs >= 5 and runs_on >= 4, (jobs, runs_on)


# ---- the checker itself (positive controls) ---------------------------------

def _wf(runs_on_yaml):
    return "on: push\njobs:\n  j:\n    runs-on: %s\n    steps: [{run: 'true'}]\n" % runs_on_yaml


@pytest.mark.parametrize("runs_on", [
    "[self-hosted, unifi-local]",
    "self-hosted",
    "[self-hosted]",
    "[ubuntu-latest, unifi-local]",
    "unifi-local",
    "my-org-runner",
    "{group: home, labels: [linux]}",
    "'${{ matrix.os }}'",
    "'${{ github.event_name == ''schedule'' && ''unifi-local'' || ''ubuntu-latest'' }}'",
    "'${{ vars.RUNNER }}'",
    "[]",
    "42",
])
def test_checker_rejects(runs_on):
    assert check_text(_wf(runs_on)) != []


@pytest.mark.parametrize("runs_on", ["ubuntu-latest", "ubuntu-24.04", "[ubuntu-latest]", "macos-latest"])
def test_checker_accepts_hosted(runs_on):
    assert check_text(_wf(runs_on)) == []


def test_checker_rejects_runner_passed_to_reusable_workflow():
    text = ("on: push\njobs:\n  a:\n    uses: o/r/.github/workflows/x.yml@v1\n"
            "    with:\n      runs-on: self-hosted-box\n")
    assert check_text(text) != []
    ok = "on: push\njobs:\n  a:\n    uses: o/r/.github/workflows/x.yml@v1\n"
    assert check_text(ok) == []


def test_checker_ignores_comments_only():
    commented = "# never self-hosted here\n" + _wf("ubuntu-latest")
    assert check_text(commented) == []
    in_step = _wf("ubuntu-latest").replace("run: 'true'", "run: 'echo self-hosted'")
    assert check_text(in_step) != []
