#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Fail a pull-request head that OpenSSF Scorecard CI-Tests would count as untested.

ADR-3659. Scorecard v5.7.0 (scripts/ci/scorecard_gate.py TOOL_COMMIT) reads only
the first 30 check suites of a merged pull request's last commit
(clients/githubrepo/graphql.go checksToAnalyze = 30; checkruns.go
checkSuites(first: 30)) and counts the pull request as tested when one of them
is completed with conclusion success from an app whose slug matches isTest()
(probes/testsRunInCI/impl.go). A head first pushed while the pull request was a
draft fills that window with draft-gated suites, so it lands untested.
Legacy status contexts can also satisfy the probe; this check reads check suites
only, so it can fail a head Scorecard would pass, never the reverse.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.ci.scorecard_gate import TOOL_COMMIT, VERSION
from scripts.lib.safe_subprocess import CommandFailed, CommandTimedOut
from scripts.lib.safe_subprocess import run as run_command

# probes/testsRunInCI/impl.go isTest() at TOOL_COMMIT, verbatim and in order.
# Upstream lower-cases the text but not the patterns, so "Cirrus CI" never matches.
TEST_PATTERNS = (
    "appveyor",
    "buildkite",
    "circleci",
    "e2e",
    "github-actions",
    "jenkins",
    "mergeable",
    "packit-as-a-service",
    "semaphoreci",
    "test",
    "travis-ci",
    "flutter-dashboard",
    "cirrus-ci",
    "Cirrus CI",
    "azure-pipelines",
    "ci/woodpecker",
    "vstfs:///build/build",
)
WINDOW = 30  # clients/githubrepo/graphql.go checksToAnalyze
SHA = re.compile(r"[0-9a-f]{40}\Z")
REPOSITORY = re.compile(r"([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)\Z")
QUERY_TIMEOUT_SECONDS = 60
QUERY = """
query($owner: String!, $name: String!, $oid: GitObjectID!) {
  repository(owner: $owner, name: $name) {
    object(oid: $oid) {
      ... on Commit {
        checkSuites(first: %d) {
          nodes { app { slug } status conclusion }
        }
      }
    }
  }
}
""" % WINDOW


def is_test(text: str | None) -> bool:
    """Mirror isTest(): lower-case the text, match each pattern as written."""
    low = (text or "").lower()
    return any(pattern in low for pattern in TEST_PATTERNS)


def suite_slug(node: dict[str, object]) -> str | None:
    """Extract a checkSuite node's GitHub App slug when present."""
    app = node.get("app")
    slug = app.get("slug") if isinstance(app, dict) else None
    return slug if isinstance(slug, str) else None


def window_verdict(nodes: list[dict[str, object]]) -> tuple[str, str]:
    """Return (pass|pending|fail, detail) for the first WINDOW suites of a head."""
    window = nodes[:WINDOW]
    for index, node in enumerate(window):
        slug = suite_slug(node)
        if (
            node.get("status") == "COMPLETED"
            and node.get("conclusion") == "SUCCESS"
            and is_test(slug)
        ):
            return "pass", f"suite {index} ({slug}) completed with success"
    # Only a test app's open suite can still become a pass; review and
    # dependency bots may leave theirs queued forever.
    open_suites = [
        i
        for i, node in enumerate(window)
        if node.get("status") != "COMPLETED" and is_test(suite_slug(node))
    ]
    if open_suites:
        return "pending", f"no test success yet; suites {open_suites} not completed"
    return (
        "fail",
        f"none of the first {len(window)} check suites is a completed test success",
    )


def fetch_nodes(repository: str, sha: str) -> list[dict[str, object]]:
    """Query GitHub GraphQL for the first WINDOW checkSuites on a commit SHA."""
    match = REPOSITORY.fullmatch(repository)
    if match is None or not SHA.fullmatch(sha):
        raise ValueError("need owner/name and a full 40-hex commit")
    executable = shutil.which("gh")
    if executable is None:
        raise ValueError("GitHub CLI is required to read check suites")
    raw = run_command(
        [
            executable,
            "api",
            "--hostname",
            "github.com",
            "graphql",
            "-f",
            f"query={QUERY}",
            "-f",
            f"owner={match.group(1)}",
            "-f",
            f"name={match.group(2)}",
            "-f",
            f"oid={sha}",
        ],
        allowed_executables=(executable,),
        check=True,
        capture_output=True,
        text=True,
        timeout_seconds=QUERY_TIMEOUT_SECONDS,
    ).stdout
    data = json.loads(raw)
    head_object = data["data"]["repository"]["object"]
    if not isinstance(head_object, dict):
        raise ValueError(f"{sha} is not a commit of {repository}")
    return as_nodes(head_object["checkSuites"]["nodes"])


def as_nodes(raw_nodes: object) -> list[dict[str, object]]:
    """Return checkSuites nodes, or raise TypeError unless they are a list of objects."""
    if not isinstance(raw_nodes, list) or not all(isinstance(item, dict) for item in raw_nodes):
        raise TypeError("checkSuites.nodes must be a list of objects")
    nodes: list[dict[str, object]] = list(raw_nodes)
    return nodes


def load_nodes(args: argparse.Namespace) -> list[dict[str, object]]:
    """Read nodes from --suites-json when given, else query GitHub for the head."""
    if args.suites_json is not None:
        return as_nodes(json.loads(args.suites_json.read_text(encoding="utf-8")))
    return fetch_nodes(args.repository, args.sha)


def record_judged() -> None:
    """Tell the aggregator this head was judged, so only another workflow restarts it (ADR-3669)."""
    output = os.environ.get("GITHUB_OUTPUT")
    if output:
        with Path(output).open("a", encoding="utf-8") as stream:
            stream.write("judged=true\n")


def parse_args() -> argparse.Namespace:
    """Read the command line."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repository", required=True)
    parser.add_argument("--sha", required=True)
    parser.add_argument("--suites-json", type=Path, help="read nodes from a file (tests)")
    return parser.parse_args()


def main() -> int:
    """Judge one head once: 0 a test passed, 1 none passed or none yet, 2 no answer."""
    args = parse_args()
    label = f"Scorecard {VERSION} ({TOOL_COMMIT[:12]}) CI-Tests"
    try:
        verdict, detail = window_verdict(load_nodes(args))
    except (OSError, ValueError, KeyError, TypeError, CommandFailed, CommandTimedOut) as exc:
        reason = " ".join(f"{type(exc).__name__}: {exc}".splitlines())
        print(
            f"::error::{label} window query failed for {args.repository}@{args.sha}: "
            f"{reason} (ADR-3659)."
        )
        return 2
    print(f"{verdict}: {detail}")
    if verdict == "pass":
        return 0
    if verdict == "pending":
        print(
            f"::error::Not decided yet for {args.sha}: {detail}. The aggregator starts again "
            "by itself (ADR-3669)."
        )
        return 1
    record_judged()
    print(
        f"::error::{label} would count {args.sha} as untested: {detail}. Publish a new head "
        "while the pull request is ready for review (ADR-3659)."
    )
    return 1


if __name__ == "__main__":
    sys.exit(main())
