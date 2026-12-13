- **New changelog fragments must link tracked evidence.** A fragment added or
  renamed by a pull request now needs at least one root-relative Markdown link
  to the tracked file, workflow, test or ADR it describes; existing fragments
  are grandfathered. `scripts/ci/check-changelog-fragment-links.py` runs in the
  blocking Deliverables Checklist job, and its hermetic fixtures cover a
  missing link, an untracked target, an external URL, a fragment-relative path,
  a renamed fragment, an image and a link hidden in code
  ([checker](scripts/ci/check-changelog-fragment-links.py),
  [tests](scripts/ci/tests/test_changelog_fragment_links.py)). Pull requests
  whose base predates the gate are grandfathered until they merge a tree that
  contains it.
