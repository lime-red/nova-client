#!/usr/bin/env python3
"""The release gate: has CI passed on this commit?

    gate.py SHA [--wait SECONDS]     # the token is read from $GITEA_TOKEN

Reads the commit statuses Gitea holds for SHA and exits 0 only when the
newest result of every "Nova Client Tests" job is "success", and both the
Python and the PowerShell jobs are among them. The event suffix of a context
("(push)", "(pull_request)") is ignored: a tag points at a commit that went
through main, and either kind of run proves it.

A release commit is usually tagged straight after it is pushed, so its tests
are still running when the deploy starts. With --wait the gate polls while
any job is pending (or none has reported yet), and decides once they settle.

Used by .gitea/workflows/deploy-prod.yml before anything reaches a board.
Python 3 standard library only: it runs on the deploy runner's system Python.
"""

import json
import os
import re
import sys
import time
import urllib.request

API = "https://gitea-hl.taild204f.ts.net/api/v1/repos/lime/nova-client"
WORKFLOW = "Nova Client Tests / "
# Each must appear at least once among the workflow's jobs.
REQUIRED_PREFIXES = ("python (", "powershell")
POLL_SECONDS = 30

EVENT = re.compile(r" \((push|pull_request|schedule|workflow_dispatch)\)$")


def latest(statuses: list[dict]) -> dict[str, dict]:
    """The newest status of each test job (event suffix dropped)."""
    out: dict[str, dict] = {}
    for s in statuses:
        context = EVENT.sub("", s["context"])
        if not context.startswith(WORKFLOW):
            continue
        job = context[len(WORKFLOW):]
        if job not in out or s["updated_at"] > out[job]["updated_at"]:
            out[job] = s
    return out


def evaluate(statuses: list[dict]) -> tuple[str, list[str]]:
    """("open" | "pending" | "closed", reasons)."""
    jobs = latest(statuses)
    reasons = []
    for prefix in REQUIRED_PREFIXES:
        if not any(job.startswith(prefix) for job in jobs):
            reasons.append(f"{WORKFLOW}{prefix}...: no result for this commit")
    if not jobs:
        return "pending", reasons
    pending = sorted(j for j, s in jobs.items() if s["status"] == "pending")
    failed = sorted(f"{j}: {s['status']}" for j, s in jobs.items()
                    if s["status"] not in ("success", "pending"))
    if failed:
        return "closed", failed + reasons
    if pending:
        return "pending", [f"{j}: pending" for j in pending]
    if reasons:
        return "closed", reasons
    return "open", sorted(jobs)


def fetch(sha: str, token: str) -> list[dict]:
    req = urllib.request.Request(
        f"{API}/commits/{sha}/statuses?limit=100",
        headers={"Authorization": f"token {token}", "Accept": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.load(resp)


def main(argv: list[str]) -> int:
    args = argv[1:]
    wait = 0
    if len(args) == 3 and args[1] == "--wait":
        wait = int(args[2])
        args = args[:1]
    if len(args) != 1 or not re.fullmatch(r"[0-9a-f]{40}", args[0]):
        print(__doc__, file=sys.stderr)
        return 2
    sha = args[0]
    token = os.environ.get("GITEA_TOKEN", "")
    if not token:
        print("GITEA_TOKEN is not set", file=sys.stderr)
        return 2

    deadline = time.monotonic() + wait
    while True:
        state, reasons = evaluate(fetch(sha, token))
        if state != "pending" or time.monotonic() >= deadline:
            break
        print(f"waiting for CI on {sha[:10]}: {', '.join(reasons) or 'nothing reported yet'}",
              flush=True)
        time.sleep(POLL_SECONDS)

    if state == "open":
        print(f"release gate open for {sha}: {', '.join(reasons)} passed")
        return 0
    print(f"release gate closed for {sha}:", *(reasons or ["no test results"]),
          sep="\n  ", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
