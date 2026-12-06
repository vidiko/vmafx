---
paths:
  - scripts/ci/check-changelog-fragment-links.py
  - scripts/ci/tests/test_changelog_fragment_links.py
invariant: New fragments link tracked, root-relative evidence; code blocks and fragment-relative paths do not count.
area: gates
---
# Changelog fragment evidence

- Gate: `check-changelog-fragment-links.py` compares added and renamed-to
  fragments against the pull request base and requires at least one Markdown
  link to a tracked file, workflow, test or ADR.
- The fragment is rendered into root `CHANGELOG.md`, so evidence links must be
  root-relative; `../../docs/...` is rejected as a broken rendered link.
- Fenced (longer closers included), indented and `<pre>` code blocks, inline
  code, HTML comments, escaped brackets and images (inline or reference-style)
  are not evidence.
- Inline destinations may contain balanced parentheses; shortcut reference
  links resolve through their definitions.
- The checker runs in the blocking `Deliverables Checklist` job. Kept here so
  the gate has one blocking owner and the release contract does not fail for a
  fragment problem. As a step in that job it inherits the port, release and
  dependency-only skip conditions; a fragment added by such a pull request is
  not checked.
- `make lint` runs the checker through `docs-fragments-check` against
  `origin/master`, so an unlinked fragment fails before push.
- A base revision that predates the checker is exempt (the job reports
  `base predates the gate; skipped`), so landing the gate does not turn every
  already-open fragment PR red; once the base contains the gate, it enforces.
- Git and checker subprocesses in the checker and its fixture tests have
  bounded timeouts, so a stalled process exits with a diagnostic instead of
  hanging the job.
- Regression: `scripts/ci/tests/test_changelog_fragment_links.py`; run it with
  the repository's pytest environment and verify the checker exits 0/1/2.
