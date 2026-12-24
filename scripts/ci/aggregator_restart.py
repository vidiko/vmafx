#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Start the Required Checks Aggregator again once a head is complete (ADR-3669).

On a pull request the aggregator takes one pass and ends: red while a sibling
workflow of the head still runs, green or red when all have ended. Nothing in
that run waits, so something has to start it again. ``aggregator-restart.yml``
calls this script when a pull-request workflow completes, and once an hour for
every open pull request, in case an event was lost.

The script starts a run and never reports a verdict: the aggregator judges the
head by itself each time. It acts on the newest aggregator run of a head only,
because the newest check run is the one the ruleset reads, and only when

- no sibling workflow of the head is still active,
- the head is the current head of an open pull request that is no draft,
- the run ended without success, and not because it waits for an approval, and
- a sibling ended after the run began. The hourly sweep also takes a run that
  says it judged nothing. A red verdict on a finished head is therefore left
  alone and cannot start itself in a loop.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.ci import ci_escalate, ci_tier

AGGREGATOR_FILE = "required-aggregator.yml"
AGGREGATOR_PATH = f".github/workflows/{AGGREGATOR_FILE}"
DRAFT_STEP = "Block draft PRs from satisfying the required check"
UNDECIDED_STEP = "Undecided, starts again by itself"
ACTIVE = frozenset({"queued", "in_progress", "requested", "waiting", "pending"})
RESTARTABLE = ("failure", "cancelled", "timed_out", "startup_failure")
# GitHub refuses the 51st attempt of a run and any re-run after 30 days.
MAX_ATTEMPTS = 45
MAX_AGE = timedelta(days=29)
MAX_SWEEP_HEADS = 40

Run = Mapping[str, object]


def _time(value: object) -> datetime:
    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))


def _runs(data: object) -> list[dict[str, object]]:
    return list(data.get("workflow_runs", [])) if isinstance(data, dict) else []


def head_runs(call: ci_escalate.Api, repository: str, head_sha: str) -> list[dict[str, object]]:
    """Every pull-request run of one commit."""
    found: list[dict[str, object]] = []
    for page in range(1, ci_tier.MAX_PAGES + 1):
        query = f"?head_sha={head_sha}&event=pull_request&per_page={ci_tier.PAGE_SIZE}&page={page}"
        runs = _runs(call("GET", f"/repos/{repository}/actions/runs{query}"))
        found.extend(runs)
        if len(runs) < ci_tier.PAGE_SIZE:
            break
    return found


def split_runs(runs: Sequence[Run]) -> tuple[Run | None, list[Run]]:
    """The newest aggregator run of a head, and the runs of every other workflow."""
    own = [run for run in runs if run.get("path") == AGGREGATOR_PATH]
    siblings = [run for run in runs if run.get("path") != AGGREGATOR_PATH]
    newest = max(own, key=lambda run: int(str(run["id"])), default=None)
    return newest, siblings


def reason_to_leave(run: Run | None, siblings: Sequence[Run], now: datetime) -> str | None:
    """Why this head needs no new pass, from the run list alone; None = look further."""
    active = [ci_escalate.run_label(item) for item in siblings if item.get("status") in ACTIVE]
    if active:
        return f"{len(active)} workflow(s) still run: {', '.join(sorted(active))}"
    if run is None:
        return "the head has no aggregator run"
    return run_blocker(run, now)


def run_blocker(run: Run, now: datetime) -> str | None:
    """Why this aggregator run cannot be started again; None = it can."""
    if run.get("status") != "completed":
        return "the aggregator run has not ended"
    if run.get("conclusion") not in RESTARTABLE:
        return f"the aggregator run ended as {run.get('conclusion')}"
    if int(str(run.get("run_attempt", 1))) >= MAX_ATTEMPTS:
        return f"the aggregator run had {MAX_ATTEMPTS} attempts; push or edit the pull request"
    if now - _time(run["created_at"]) > MAX_AGE:
        return "the aggregator run is too old to re-run; push or edit the pull request"
    return None


def is_current_head(call: ci_escalate.Api, repository: str, run: Run) -> bool:
    """Whether the run's commit is the head of an open pull request that is no draft."""
    source = run.get("head_repository")
    owner = source.get("owner", {}).get("login") if isinstance(source, dict) else None
    if not owner:
        return False
    head = quote(f"{owner}:{run['head_branch']}", safe="")
    pulls = call("GET", f"/repos/{repository}/pulls?state=open&head={head}&per_page=100")
    return isinstance(pulls, list) and any(
        pull["head"]["sha"] == run["head_sha"] and not pull.get("draft") for pull in pulls
    )


def step_conclusions(call: ci_escalate.Api, repository: str, run: Run) -> dict[str, object]:
    """The step conclusions of the run's latest attempt."""
    data = call("GET", f"/repos/{repository}/actions/runs/{run['id']}/jobs?per_page=100")
    jobs = data.get("jobs", []) if isinstance(data, dict) else []
    return {step["name"]: step.get("conclusion") for job in jobs for step in job.get("steps", [])}


def restart_head(
    call: ci_escalate.Api, repository: str, head_sha: str, *, sweep: bool, now: datetime
) -> str:
    """Start the aggregator of one head again when it is due; returns what was done."""
    run, siblings = split_runs(head_runs(call, repository, head_sha))
    reason = reason_to_leave(run, siblings, now)
    if reason is not None or run is None:
        return f"left alone, {reason}"
    began = _time(run.get("run_started_at") or run["created_at"])
    due = any(_time(item["updated_at"]) >= began for item in siblings)
    if not due and not sweep:
        return "left alone, every workflow ended before the aggregator run began"
    if not is_current_head(call, repository, run):
        return "left alone, not the head of an open pull request that is ready for review"
    steps = step_conclusions(call, repository, run)
    if steps.get(DRAFT_STEP) == "failure":
        return "left alone, the run was started for a draft"
    if not due and steps.get(UNDECIDED_STEP) != "success":
        return "left alone, the aggregator has judged this head"
    call("POST", f"/repos/{repository}/actions/runs/{run['id']}/rerun")
    return f"started aggregator run {run['id']} again"


def sweep_heads(call: ci_escalate.Api, repository: str) -> list[str]:
    """Open pull-request heads with an aggregator run that ended without success."""
    current: set[str] = set()
    for page in range(1, ci_tier.MAX_PAGES + 1):
        path = f"/repos/{repository}/pulls?state=open&per_page={ci_tier.PAGE_SIZE}&page={page}"
        pulls = call("GET", path)
        if not isinstance(pulls, list):
            break
        current.update(pull["head"]["sha"] for pull in pulls if not pull.get("draft"))
        if len(pulls) < ci_tier.PAGE_SIZE:
            break
    ended: list[dict[str, object]] = []
    for status in RESTARTABLE:
        query = f"?event=pull_request&status={status}&per_page={ci_tier.PAGE_SIZE}"
        path = f"/repos/{repository}/actions/workflows/{AGGREGATOR_FILE}/runs{query}"
        ended.extend(_runs(call("GET", path)))
    ended.sort(key=lambda run: int(str(run["id"])), reverse=True)
    heads = dict.fromkeys(str(run["head_sha"]) for run in ended if run["head_sha"] in current)
    if len(heads) > MAX_SWEEP_HEADS:
        print(f"aggregator-restart: {len(heads)} heads, the newest {MAX_SWEEP_HEADS} are read")
    return list(heads)[:MAX_SWEEP_HEADS]


def restart_heads(
    call: ci_escalate.Api, repository: str, heads: Sequence[str], *, sweep: bool, now: datetime
) -> int:
    """Work through the heads; one that fails is named and does not stop the rest."""
    failed = 0
    for head_sha in heads:
        try:
            done = restart_head(call, repository, head_sha, sweep=sweep, now=now)
        except ci_escalate.API_ERRORS as exc:
            failed += 1
            done = ci_escalate.failure({"name": "aggregator"}, exc)
        print(f"aggregator-restart: {head_sha}: {done}", flush=True)
    return failed


def main() -> int:
    env = os.environ
    token = env.get("GH_TOKEN", "")
    repository = env.get("GITHUB_REPOSITORY", "")
    if not token or not repository:
        print("aggregator-restart: GH_TOKEN and GITHUB_REPOSITORY are required", file=sys.stderr)
        return 2
    call = ci_escalate.api_call(env.get("GITHUB_API_URL", "https://api.github.com"), token)
    head_sha = env.get("HEAD_SHA", "")
    try:
        heads = [head_sha] if head_sha else sweep_heads(call, repository)
    except ci_escalate.API_ERRORS as exc:
        print(f"aggregator-restart: {exc}", file=sys.stderr)
        return 1
    now = datetime.now(timezone.utc)
    failed = restart_heads(call, repository, heads, sweep=not head_sha, now=now)
    if failed:
        print(f"aggregator-restart: {failed} of {len(heads)} heads failed", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
