#!/usr/bin/env python3
"""Report any way a public repository could schedule a job on a self-hosted runner.

A fork opens a pull request, its own code runs. On a GitHub-hosted runner that is the product working
as designed; on this organization's self-hosted runners it is not sandboxed by the product. What such
a job reaches is written in the private repository that owns those runners, and is not restated here:
this repository and its Actions logs are public.

    python3 tools/check_runner_exposure.py

Exit codes: 0 nothing exposed, 1 something is, 2 the run could not be trusted.

Two checks. The platform control — a runner group that refuses public repositories — is the one that
holds; the workflow scan catches a label asking for a runner before the group ever has to refuse it.

⚠ A third way in is NOT checked: a runner registered on a repository itself belongs to no group, so
no group refuses it. Reading that needs `Administration: read` on every repository of the
organisation, declined on 2026-11-26 as too broad a grant for a counter. The gap is unwatched.

It needs ONE permission on the GitHub App: Organization → Self-hosted runners → Read. Without it
`check_groups` exits 2 rather than reporting anything, which is the intended failure, not a finding.

Why an ALLOW-list of hosted labels and not a deny-list on `self-hosted`: the runners register with
`--no-default-labels`, so they do not carry it. They answer to a custom label, and a deny-list would
read `runs-on: [t37]` as clean. Anything this cannot positively identify as GitHub-hosted is a
finding, expressions included — a `runs-on` no one can evaluate is not one anybody has cleared.

Only public repositories are read, and only their names are printed: these Actions logs are public.
"""
from __future__ import annotations

import json
import subprocess
import sys
from typing import NoReturn

try:
    import yaml
except ImportError:                       # exit 1 means a finding; a missing dependency is not one
    print("✗ PyYAML is not installed — refusing to call an unreadable workflow set clean",
          file=sys.stderr)
    sys.exit(2)

# GitHub's hosted images, listed in full rather than matched by a pattern. A pattern is a PREFIX
# allow-list: `ubuntu-vps04` is a label anyone can give a self-hosted runner, and
# `ubuntu-latest-8-cores` is an org-defined larger runner — both would read as hosted. Adding an
# entry here is the deliberate act of saying it is hosted.
HOSTED = frozenset({
    "ubuntu-latest", "ubuntu-24.04", "ubuntu-24.04-arm", "ubuntu-22.04", "ubuntu-22.04-arm",
    "windows-latest", "windows-2025", "windows-2022", "windows-11-arm",
    "macos-latest", "macos-15", "macos-15-intel", "macos-14", "macos-13",
})
# A fork's code runs on these two, and only these two.
FORK_EVENTS = {"pull_request", "pull_request_target"}


def die(message: str) -> NoReturn:
    """Exit 2, never 1: a scheduled run must tell a broken tool from a real finding."""
    print(f"✗ {message}", file=sys.stderr)
    sys.exit(2)


def gh(*args: str) -> str:
    """Any gh failure is fatal: a partial read would understate the exposure."""
    done = subprocess.run(["gh", *args], capture_output=True, text=True, encoding="utf-8")
    if done.returncode != 0:
        die(f"gh {' '.join(args)}\n{done.stderr.strip()}")
    return done.stdout


def public_repos(org: str) -> list[str]:
    """`--paginate` applies `--jq` per page, so this reads newline-delimited lines, not one array."""
    lines = gh("api", f"orgs/{org}/repos?per_page=100&type=all", "--paginate",
               "--jq", '.[] | "\\(.name)\\t\\(.private)"').split("\n")
    rows = [line.split("\t") for line in lines if line]
    # An organization with no public repository is possible; a read returning nothing at all is not.
    if not rows:
        die("the repository listing came back empty — refusing to call that no exposure")
    return sorted(name for name, private in rows if private == "false")


def labels_of(runs_on) -> list[str]:
    """`runs-on` is a string, a list, or a mapping with `group`/`labels`."""
    if isinstance(runs_on, str):
        return [runs_on]
    if isinstance(runs_on, list):
        return [str(x) for x in runs_on]
    if isinstance(runs_on, dict):
        got = runs_on.get("labels") or []
        got = [got] if isinstance(got, str) else list(got)
        # A group is named, not described: it cannot be judged from the file.
        return got + ([f"group:{runs_on['group']}"] if "group" in runs_on else [])
    return [repr(runs_on)]


def fork_reachable_jobs(text: str):
    """Yield (job name, label) for every job a fork's pull request could schedule."""
    loaded = yaml.safe_load(text)
    if not isinstance(loaded, dict):
        return
    # PyYAML reads the unquoted key `on` as the boolean True.
    triggers = loaded.get("on", loaded.get(True))
    names = set(triggers) if isinstance(triggers, (dict, list)) else {triggers}
    if not (names & FORK_EVENTS):
        return
    for name, job in (loaded.get("jobs") or {}).items():
        if not isinstance(job, dict) or "runs-on" not in job:
            # A `uses:` job is NOT read: the callee carries `workflow_call`, which this function skips
            # before it ever looks at a job. A public caller whose reusable declares a self-hosted
            # label therefore reads clean. Following local `uses: ./…` is the fix. No ticket yet —
            # this repository has issues disabled, so it belongs where those runners are owned.
            continue
        for label in labels_of(job["runs-on"]):
            yield name, label


def check_groups(org: str) -> list[str]:
    """The control that actually holds: a runner group can refuse public repositories outright."""
    raw = gh("api", f"orgs/{org}/actions/runner-groups")
    groups = json.loads(raw).get("runner_groups")
    if not groups:
        die("no runner group came back — the token may lack `self-hosted runners: read`, and an "
            "unread group is not a safe one")
    return [g["name"] for g in groups if g.get("allows_public_repositories")]


# NOT checked, and deliberately: a runner registered on a repository itself belongs to no group, so no
# group refuses it. Reading that needs `Administration: read` on every repository of the organisation —
# a broad grant for a counter, declined on 2026-11-26. The gap is real and unwatched; closing it means
# granting that permission, not editing this file.


def check_workflows(org: str, repos: list[str]) -> tuple[list[str], int]:
    """Returns the findings AND how many jobs were judged: zero judged is a vacuous `clean`."""
    findings, judged = [], 0
    for repo in repos:
        listing = subprocess.run(
            ["gh", "api", f"repos/{org}/{repo}/contents/.github/workflows", "--jq", ".[].name"],
            capture_output=True, text=True, encoding="utf-8")
        if listing.returncode != 0:          # a repository with no workflow directory
            continue
        for workflow in listing.stdout.split():
            text = gh("api", f"repos/{org}/{repo}/contents/.github/workflows/{workflow}",
                      "-H", "Accept: application/vnd.github.raw")
            try:
                jobs = list(fork_reachable_jobs(text))
            except yaml.YAMLError as exc:
                die(f"{repo}/{workflow} does not parse ({exc.__class__.__name__}) — refusing to "
                    f"call a file it cannot read clean")
            for job, label in jobs:
                judged += 1
                if label not in HOSTED:
                    findings.append(f"{repo}/{workflow} job {job}: runs-on {label}")
    return findings, judged


def main() -> int:
    if len(sys.argv) > 2:
        die("usage: check_runner_exposure.py [org] — it reports and never writes")
    org = sys.argv[1] if len(sys.argv) == 2 else "ekwi-tech"

    repos = public_repos(org)
    permissive = check_groups(org)
    reachable, judged = check_workflows(org, repos)

    print(f"{len(repos)} public repositor{'y' if len(repos) == 1 else 'ies'} in {org}: "
          + ", ".join(repos))
    if not permissive and not reachable:
        # Saying how many were judged, because zero judged is a vacuous `clean` and it must show.
        scanned = (f"the {judged} job(s) a fork can schedule ask for a GitHub-hosted label" if judged
                   else "no job in a public repository is reachable by a fork at all")
        print(f"✓ no runner group admits public repositories, and {scanned}")
        return 0

    if permissive:
        print(f"  ~ runner group(s) admitting public repositories: {', '.join(permissive)}")

    for finding in reachable:
        print(f"  ~ {finding}")
    print("\n✗ a fork's pull request could run its own code on a self-hosted runner", file=sys.stderr)
    return 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:                  # exit 1 means a finding; a crash must never say that
        print(f"✗ unexpected failure: {exc!r}", file=sys.stderr)
        sys.exit(2)
