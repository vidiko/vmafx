# Research-3673: Choosing a maintenance target

The [maintenance decision](../adr/3673-maintenance-01-release-target.md)
compares the verified `v0.1.2` commit `4c4ad22198` with `master` at
`b56a73dfd2` on 2026-12-27.

## What changed

The two revisions are 69 commits apart. The container scoring, colour handling
and provenance fixes precede a new timeline schema. The generated release pull
request for the default branch proposes 0.2.0. Overriding its version would
include the schema in the patch.

```sh
git rev-list --left-right --count v0.1.2...b56a73dfd2
git log --oneline v0.1.2..b56a73dfd2 -- core/src pkg/tune
```

## How to check the branch boundary

The
[pinned-action](https://github.com/googleapis/release-please-action/blob/27f1e904f8f8f51ba798e71484ab92895a74d0dc/action.yml)
exposes `target-branch`. The two invocations must agree on that input.
Selecting it from a workflow on the default branch lets maintainers use the
same release App and frozen-cut checks.

The original ruleset and queue triggers covered only the default branch. The
tests below remove the queue from a simulated maintenance branch and remove
the branch from a required workflow. Both omissions must be detected.

```sh
python3 -m unittest scripts.ci.tests.test_merge_group_workflow_contract scripts.dev.tests.test_repository_security
bash scripts/release/tests/test-release-please-draft-gate.sh
```
