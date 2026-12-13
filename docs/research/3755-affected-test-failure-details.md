<!-- markdownlint-disable MD013 -->
# Research-3755: affected-tests failure details (2026-12-06)

**Date**: 2026-12-06
**Issue**: #3755

## Problem

`scripts/ci/run_affected_suites.py` runs pytest with `--junitxml`, then deletes
the report. `parse_junit` kept only failed test names, so `_failure_details`
printed `FAILED <nodeid>` with no assertion message or traceback. A pre-push
failure that did not reproduce left no evidence to debug.

## Options

| Option | Result |
| --- | --- |
| Parse the JUnit `<failure>` / `<error>` payloads | Keeps the data pytest already recorded; no extra process or file after the run |
| Keep the JUnit file on failure and print its path | Preserves everything, but leaves a temporary report behind and still requires a second command to inspect it |
| Print pytest stdout on every failed suite | Covers the common case, but the runner already captures structured results and stdout can be much larger than the actionable excerpt |

## Decision

Parse the JUnit payloads. For each of the first 10 failures, print the
`<failure>` and `<error>` messages plus a bounded traceback tail. Pytest can emit
both nodes for one testcase when a test fails and teardown also errors, so both
payloads are retained.

Bounds: 400 characters per message, the last 20 traceback lines, and 2000
traceback characters split across the payloads. These keep a large failure from
flooding the pre-push log while preserving the assertion or setup message.

## Evidence

- Implementation: `scripts/ci/run_affected_suites.py`
- Tests: `scripts/ci/tests/test_run_affected_suites.py`
- User-facing behavior: `docs/development/test-suites.md`
