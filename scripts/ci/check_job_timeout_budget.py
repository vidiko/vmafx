#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Hold every workflow job's time limit at or above the sum of its step limits.

A step's ``timeout-minutes`` only means something when the job can run that
long. On 2026-10-22 the MCP Smoke job had a 35-minute limit and an apt step
with a 20-minute limit; a slow mirror took 19m59s, the job hit its own limit
in the build and was cancelled, though no step overran its cap.

For every job under ``.github/workflows/`` that has ``steps:``, this check
adds the ``timeout-minutes`` of its steps and fails when the job's own
``timeout-minutes`` is smaller. A job without a limit has GitHub's default of
360 minutes. A limit that is not a whole number (an expression) cannot be
checked and fails closed. Size a job limit as the step caps plus 1.25 times
the measured longest healthy run of the uncapped steps (ADR-3367).

A job running steps without its own limit is a finding (2026-11-06, the
job-timeout sweep: 28 jobs had none; bound max(5, 2 x p95) per job).

A step that runs ``apt-get install`` without its own ``timeout-minutes`` is a
finding too: on 2026-10-23 an uncapped install of ``libcudart12`` took 30
minutes on a slow mirror and the Coverage Gate hit its job limit. A workflow
file listed in ``UNCAPPED_APT_EXCEPTIONS`` is exempt from that rule until its
expiry date; past it, the file fails like one without an exception.

An APT fetch step with its own limit must allow the full retry window plus
five minutes for the install (ADR-3660).

A job of up to ``SHORT_JOB_MINUTES`` that may check out the full history needs
an unconditional first attempt and one retry. Only an omitted depth or a known
positive integer proves a shallow checkout. Each attempt needs a timeout of
1 to 3 minutes. On 2026-12-25 one checkout hung for the 5 minutes of the
Python Lint job and the pull request left the merge queue. The same day one
lasted the 10 minutes of a Tidy Metal plan
(ADR-3671). A workflow file this repository cannot edit is a dated exception in
``.config/lint-exceptions.d/checkout-limit.toml``.

Exit 0 when every limit holds, 1 on a budget finding, 2 on a workflow it
cannot read or a limit it cannot evaluate.
"""

from __future__ import annotations

import argparse
import datetime
import re
import sys
from math import ceil
from pathlib import Path
from typing import Any

import yaml  # type: ignore[import-untyped]  # no PyYAML stubs in the hook environment

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from scripts.ci import lint_exceptions  # noqa: E402
from scripts.lib.shell_lines import join_continuation_lines  # noqa: E402

WORKFLOW_DIR = ROOT / ".github" / "workflows"
GITHUB_DEFAULT_JOB_MINUTES = 360
# ADR-3537 and ADR-3660 pin 30 retries, about 13 minutes of per-file backoff.
APT_ACQUIRE_RETRIES = 30
APT_RETRY_DELAY_CAP_SECONDS = 30
APT_RETRY_WINDOW_SECONDS = sum(
    min(2**n, APT_RETRY_DELAY_CAP_SECONDS) for n in range(APT_ACQUIRE_RETRIES)
)
APT_STEP_FLOOR_MINUTES = ceil(APT_RETRY_WINDOW_SECONDS / 60) + 5
APT_FETCH_COMMAND = re.compile(
    r"(?<![\w.-])apt-get[ \t]+"
    r"(?:(?:-o|-c|--option|--config-file)[ \t]+[^\s;&|]+[ \t]+|--?[^\s;&|]+[ \t]+)*"
    r"(?:install|update)(?![\w./-])"
)
APT_FETCH_HELPER = re.compile(
    r"(?<![\w.-])(?:apt-install-cached\.sh|install-llvm\.sh|install-intel-ocloc\.sh|"
    r"install-cuda-toolkit\.sh|install-intel-oneapi\.sh|scripts/setup/ubuntu\.sh)(?![\w./-])"
)

# A job with at most this much time and a full-history checkout must bound that
# checkout and repeat it once (ADR-3671): a stalled fetch otherwise uses up the
# whole job, and the cancelled job takes the pull request out of the merge queue.
SHORT_JOB_MINUTES = 10
CHECKOUT_MAX_MINUTES = 3
CHECKOUT_ACTION = "actions/checkout@"
CHECKOUT_RULE = "checkout-limit"  # its declared exceptions

# Workflow files whose apt steps get their caps in one follow-up pull request
# each (ledger vmafx-coverage-apt-cache). Category B, entered 2026-10-23,
# expiry entry date plus 3 days. Remove a line when its file is capped.
UNCAPPED_APT_EXCEPTIONS: dict[str, datetime.date] = {}


class LimitError(ValueError):
    """A ``timeout-minutes`` value that is not a whole number of minutes."""


def minutes(value: Any, where: str) -> int:
    """The whole minutes of a ``timeout-minutes`` value, or ``LimitError``."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise LimitError(f"{where}: timeout-minutes {value!r} is not a whole number")
    return value


def runs_apt_install(step: dict[str, Any]) -> bool:
    """True when a step's shell script installs apt packages, continued lines joined."""
    run = step.get("run")
    return isinstance(run, str) and any(
        "apt-get install" in line for line in join_continuation_lines(run)
    )


def fetches_apt(step: dict[str, Any]) -> bool:
    """Return whether the run text names an APT fetch command or allow-listed helper."""
    run = step.get("run")
    return isinstance(run, str) and any(
        APT_FETCH_COMMAND.search(line) or APT_FETCH_HELPER.search(line)
        for line in join_continuation_lines(run)
    )


def is_checkout(step: Any) -> bool:
    """True when a step runs actions/checkout; GitHub ignores the case of the name."""
    return isinstance(step, dict) and str(step.get("uses", "")).lower().startswith(CHECKOUT_ACTION)


def full_history(step: dict[str, Any]) -> bool:
    """Treat a checkout as potentially full unless its depth is provably shallow."""
    inputs = step.get("with", {})
    if not isinstance(inputs, dict):
        return True
    depth = inputs.get("fetch-depth", 1)
    return re.fullmatch(r"0*[1-9][0-9]*", str(depth)) is None


def repeats_checkout(step: Any, first: dict[str, Any]) -> bool:
    """True when ``step`` runs the checkout ``first`` again after it did not succeed."""
    return (
        is_checkout(step)
        and "timeout-minutes" in step
        and step.get("if") == f"steps.{first.get('id')}.outcome != 'success'"
        and not step.get("continue-on-error")
        and (step["uses"], step.get("with")) == (first["uses"], first.get("with"))
    )


def checkout_findings(where: str, limit: int, steps: list[Any]) -> list[str]:
    """Report the full-history checkouts of a short job that a slow fetch can hold up."""
    if limit > SHORT_JOB_MINUTES:
        return []
    findings: list[str] = []
    for index, step in enumerate(steps):
        if not is_checkout(step) or not full_history(step):
            continue
        location = f"{where}, {step.get('name', f'step {index}')}"
        if "timeout-minutes" in step:
            cap = minutes(step["timeout-minutes"], location)
            if not 1 <= cap <= CHECKOUT_MAX_MINUTES:
                findings.append(
                    f"{location}: full-history checkout requires timeout-minutes"
                    f" from 1 to {CHECKOUT_MAX_MINUTES} (ADR-3671)"
                )
        if index and is_checkout(steps[index - 1]) and repeats_checkout(step, steps[index - 1]):
            continue
        following = steps[index + 1] if index + 1 < len(steps) else None
        bounded = "timeout-minutes" in step and step.get("continue-on-error") is True
        if "if" in step:
            findings.append(f"{location}: first checkout attempt must be unconditional (ADR-3671)")
        elif not (bounded and step.get("id") and repeats_checkout(following, step)):
            findings.append(
                f"{location}: full-history checkout in a job of up to {SHORT_JOB_MINUTES}"
                " minutes has no own time limit with one retry (ADR-3671)"
            )
    return findings


def apt_exempt(workflow: str, today: datetime.date) -> bool:
    """True while ``workflow`` holds an unexpired uncapped-apt exception."""
    expiry = UNCAPPED_APT_EXCEPTIONS.get(workflow)
    return expiry is not None and today <= expiry


def job_findings(
    workflow: str, doc: Any, today: datetime.date | None = None, *, hold_checkout: bool = True
) -> list[str]:
    """Report missing job caps, job caps below their step sum and step cap findings."""
    exempt = apt_exempt(workflow, today or datetime.date.today())
    findings: list[str] = []
    jobs = doc.get("jobs") if isinstance(doc, dict) else None
    if not isinstance(jobs, dict):
        return findings
    for job_id, job in jobs.items():
        if not isinstance(job, dict) or not isinstance(job.get("steps"), list):
            continue  # a reusable-workflow call has no steps of its own
        where = f"{workflow}: job {job_id}"
        if "timeout-minutes" not in job:
            findings.append(
                f"{where}: declares no timeout-minutes"
                f" (GitHub default {GITHUB_DEFAULT_JOB_MINUTES} minutes)"
            )
        limit = minutes(job.get("timeout-minutes", GITHUB_DEFAULT_JOB_MINUTES), where)
        if hold_checkout:
            findings.extend(checkout_findings(where, limit, job["steps"]))
        step_sum = 0
        for index, step in enumerate(job["steps"]):
            if not isinstance(step, dict):
                continue
            name = step.get("name", f"step {index}")
            if "timeout-minutes" in step:
                cap = minutes(step["timeout-minutes"], f"{where}, {name}")
                step_sum += cap
                if cap < APT_STEP_FLOOR_MINUTES and fetches_apt(step):
                    findings.append(
                        f"{where}, {name}: apt step cap {cap} is below the APT retry window floor "
                        f"{APT_STEP_FLOOR_MINUTES} minutes (ADR-3660)"
                    )
            elif runs_apt_install(step) and not exempt:
                findings.append(f"{where}, {name}: apt-get install step has no timeout-minutes")
        if limit < step_sum:
            findings.append(
                f"{where}: timeout-minutes {limit} is below its step caps' sum {step_sum}"
            )
    return findings


def check(directory: Path) -> list[str]:
    """The findings of every workflow file in ``directory``."""
    findings: list[str] = []
    for path in sorted(directory.iterdir()):
        if path.suffix not in (".yml", ".yaml") or not path.is_file():
            continue
        doc = yaml.safe_load(path.read_text(encoding="utf-8"))
        held = bool(lint_exceptions.still_read(CHECKOUT_RULE, [str(path)]))
        findings.extend(job_findings(path.name, doc, hold_checkout=held))
    return findings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Hold every workflow job's time limit at or above its step limits' sum."
    )
    parser.add_argument("--dir", type=Path, default=WORKFLOW_DIR, help="workflow directory")
    args = parser.parse_args(argv)
    try:
        findings = check(args.dir)
    except (OSError, yaml.YAMLError, LimitError) as exc:
        print(f"check_job_timeout_budget: cannot check {args.dir}: {exc}", file=sys.stderr)
        return 2
    for line in findings:
        print(f"check_job_timeout_budget: {line}", file=sys.stderr)
    if findings:
        print(
            "check_job_timeout_budget: cap each apt step at 1.25 times its slowest measured"
            f" run and at least {APT_STEP_FLOOR_MINUTES} minutes for the APT retry window"
            " (ADR-3660); raise the job limit to the step caps plus 1.25 times the measured"
            " longest healthy run of the other steps; give every job timeout-minutes of"
            " max(5, 2 x p95) of its recent successful runs",
            file=sys.stderr,
        )
        return 1
    print("every job's timeout-minutes covers the sum of its step caps")
    return 0


if __name__ == "__main__":
    sys.exit(main())
