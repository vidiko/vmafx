<!-- markdownlint-disable MD013 -->
# Python dependency hash-locking and supply-chain policy

VMAFx enforces cryptographic artifact hashes (`--require-hashes`) for all Python
dependency installations across the repository. This guarantees reproducible,
hermetic builds, protects against upstream PyPI package mutation or dependency
confusion, and satisfies OpenSSF Scorecard supply-chain integrity criteria.

## Overview

All Python dependencies are declared in input requirements files (`.in`,
`pyproject.toml`,
`docs/requirements.txt`) and deterministically locked with SHA-256 artifact
digests
into lock files (`requirements/locks/*.txt`, `*/*-lock.txt`).

The central authority is `requirements/locks/manifest.json`, which pairs every
lock file with its source files and compilation arguments using a reviewed,
pinned
version of `uv` (`uv_version` in `requirements/locks/manifest.json`).
`check`, `bootstrap-uv`, and `write` reject a manifest input whose `uv` pin differs from
`uv_version` (`test_check_rejects_manifest_only_bump` and
`test_check_rejects_tooling_input_only_bump` for `check`,
`test_mismatched_input_refused_before_uv_runs` for `bootstrap-uv`, and
`test_write_rejects_mismatch_before_running_uv` for `write` in
`scripts/ci/tests/test_python_dependency_locks.py`). Renovate keeps both files visible
and groups the `requirements/locks/tooling-tests.in` pin with `uv_version` through the
`uv (lock generator, all managers)` group in `renovate.json`, guarded by
`test_checked_in_config_owns_uv_pins` in `scripts/ci/tests/test_renovate_file_patterns.py`.
The guard mirrors Renovate's package-rule matching for the keys it models and
reports a rule that may apply to a `uv` pin through a matcher, glob pattern, or
`matchCurrentVersion` value it does not model
(`test_unmodeled_package_rule_matcher_fails_closed`).
Renovate’s `minimumGroupSize` threshold (`test_uv_group_requires_both_updates`) only
postpones creation of a new branch, so the `check` hook still rejects a pull request that
changes just one pin.

The checker recognizes `uv` by its case-insensitive, PEP 503-normalized package
name. It checks `==` and `===` pins with optional extras, whitespace, and
environment markers. In `.in` and `.txt` files it joins backslash-continued
lines and reports the first physical line. In TOML files it checks strings in
`project.dependencies`, `project.optional-dependencies` groups,
`dependency-groups` arrays, and `build-system.requires`. It reports the dotted
TOML key and skips dependency group include tables. Malformed TOML fails the check.

Guides point at that field and never restate the number:
`check_python_dependency_locks.py check` refuses any Markdown line that echoes
a uv version (with optional leading `v`, e.g. `vX.Y.Z` or `X.Y.Z`) within 40 characters
of `uv_version`, `vmafx-uv-version` (in either order), or `uv` directly followed by a
version pin in prose or code (`uv X.Y.Z`, `uv vX.Y.Z`, `uv==X.Y.Z`, `uv@X.Y.Z`,
`pinned uv X.Y.Z`, or a quoted `uv` before a quoted version), outside
`CHANGELOG.md`, `changelog.d/`, `docs/changelog-archive/`, the dated records
in `docs/research/`, `docs/state.md`, `docs/rebase-notes.md` and `docs/rebase-notes.d/`,
and the decision records under `docs/adr/`.
Soft-wrapped two-line echoes (where the tool name and version number are split
across a line break) are a known gap and are not caught by the single-line scanner.

The manifest validates every path it names:

- Outputs, inputs and alias consumer bindings are local repo-relative paths
  under both POSIX and Windows path semantics.
- Drive/UNC or POSIX absolutes, traversal, remote references and surrounding
  whitespace fail validation.
- Each install command may name the lock's repository output or one of its
  explicit `install_aliases`. Aliases exist only for reviewed paths created by
  container copies or platform scripts.
- Each alias is bound to an explicit repo-relative consumer path and context,
  so unrelated workflows cannot consume alias paths.
- Consumer identity is exact after separator normalization: a nested
  `evil/scripts/setup/ubuntu.sh` path does not inherit the alias authority
  assigned to `scripts/setup/ubuntu.sh`. The checker never trusts a matching
  basename or suffix, and it rejects unreferenced aliases.

### Architecture

```text
Input manifests (.in, pyproject.toml)
         │
         ▼
uv pip compile (pinned uv_version) ───► Manifest Writer (make python-locks-write)
         │
         ▼
Committed hash-lock files (*.txt, *-lock.txt)
         │
         ├─────────────────────────────────────────┐
         ▼                                         ▼
CI Workflows & Dockerfiles                Local Workstation (make lint-tools, cythonize-deps)
(pip install --require-hashes -r ...)     (pip install --require-hashes -r ...)
```

## Available targets

| Command | Purpose |
| --- | --- |
| `make python-locks-check` | Validates that all lock files match their inputs and that every executed `pip install` in the repo uses `--require-hashes` or local `--no-deps`. Offline, fast. |
| `make python-locks-write` | Networked refresh: runs the pinned `uv` compiler to update all lock files and re-stamp metadata headers. |
| `python3 scripts/ci/check_python_dependency_locks.py bootstrap-uv --output FILE` | Compiles a temporary hash-pinned generator lock when the installed uv differs from the reviewed version. Pass a new or throwaway path (`.github/workflows/python-lock-refresh.yml` uses `$RUNNER_TEMP/uv-bootstrap.txt`): `bootstrap-uv` removes `FILE` when the versions match (`test_matching_version_removes_stale_output`), and when they differ it removes any existing `FILE` before compiling and leaves no file if compilation fails without restoring the old one (`test_failed_bootstrap_compile_leaves_no_output`). It refuses, before uv runs, a `FILE` inside the repository that the lock scan reads as a lock file: a `*-lock.txt` name, or a `.txt` file directly in `requirements/locks/` (`test_lock_scan_path_cannot_be_bootstrap_destination`). |
| `make lint-tools` | Installs project linting tools (`ruff`, `black`, `mypy`) into `.venv` from `requirements/locks/dev-linters.txt` using `--require-hashes`. |
| `make cythonize-deps` | Installs C-extension build dependencies (`Cython`, `numpy`, `setuptools`, `packaging`) from `requirements/locks/cythonize.txt` using `--require-hashes`. |
| `python3 -m pip install --require-hashes -r requirements/locks/nox.txt` | Installs the reviewed Nox release and its transitive dependencies before running local package sessions. |

## Automatic lock refresh

[ADR-3560](../adr/3560-python-lock-refresh.md) records automatic refresh when a
dependency-update branch changes a manifest input. The workflow publishes
manifest outputs as a signed-off release-bot commit. The DCO exemption covers
only live entries among the 30 exact paths in
`.config/lint-exceptions.d/dco-python-lock-refresh.toml`; a new output needs a
new operator grant. If the branch moves or is deleted, publication fails without
overwriting it. The next input change runs refresh again; otherwise rerun it
against the current tip.

The workflow splits the refresh across two jobs so the release-bot token never
meets the freshly compiled tool (#3702). The `regenerate` job runs with
`contents: read`, references no secret, and installs the pinned uv, bootstraps
the reviewed one, regenerates the locks with `check_python_dependency_locks.py
write`, and hands the changed outputs to `lock_refresh_publish.py stage`, which
stray-checks the refresh and stages them as a workflow artifact. The
`publish-locks` job (which `needs: regenerate`) restores the staged files with
`lock_refresh_publish.py restore` -- the restore accepts exactly the manifest
outputs as the allow-list and refuses a branch that moved meanwhile -- then
mints the release-bot installation token and runs `lock_refresh_publish.py
publish` to commit and push the outputs when they changed. The token exists
only in `publish-locks`; `regenerate` and the artifact between the jobs carry
no secret.

The token-bearing job runs only a default-branch snapshot: it fetches the
default branch into `$RUNNER_TEMP/python-lock-trusted` and takes both the
scripts and the `requirements/locks/manifest.json` allow-list from there, so a
Renovate branch can neither run code with the token nor widen the allow-list.
The artifact `repo/` directory must be a real directory of the artifact; a
link there is refused rather than used as the containment boundary, and the
carrier refuses a staged file or list past its byte ceiling.

A uv bump changes `tooling-tests.in` and the manifest's `uv_version` while
`tooling-tests.txt` still pins the old uv. The job installs that old uv, then
`check_python_dependency_locks.py bootstrap-uv` uses it to compile the
generator lock into a temporary hash-pinned file. The job installs the reviewed
uv from that file and runs `write` to regenerate every lock with it.
`test_stale_tooling_lock_regenerates_after_bootstrap` exercises this recovery.
`test_checked_in_workflow_has_the_required_shape` in
`scripts/ci/tests/test_python_lock_refresh_workflow.py` checks the step order.
The bootstrap install covers the whole generator entry (every package in the
temporary hash-pinned lock that `bootstrap-uv` compiles, not only uv). Because
that lock is compiled at run time and never committed, its packages enter the
job environment before review, matching what `write` then commits for review.
The job installs the old uv from the committed `tooling-tests.txt` hashes, so if
those release files are deleted from PyPI, the hashes stop installing and the
bump needs manual lock regeneration. A yanked release still installs from the
exact `==` pin under pip (PEP 592, Installers, suggested approach 1), though
PEP 592 lets an installer refuse it.

In `renovate.json`, the `custom.regex` manager for `uv_version` matches only
three-part `X.Y.Z` releases (`[0-9]+\.[0-9]+\.[0-9]+`), so a four-part or
pre-release uv version is not extracted and splits the update group, while
`check` still refuses a one-sided bump.

## How to add or update a dependency

1. **Update the source specification**:
   - For developer linters: edit `requirements/locks/dev-linters.in`.
   - For documentation: edit `docs/requirements.txt`.
   - For python package: edit `python/pyproject.toml` or
     `python/requirements-*.in`.
   - For MCP server: edit `mcp-server/vmaf-mcp/pyproject.toml`.
   - For AI / training: edit `ai/pyproject.toml`.
   - For a Nox package session: edit that package's `pyproject.toml` and its
     manifest entry; use an overlay `.in` file only for test tools not declared
     by the package.

2. **Regenerate lock files**:

   ```bash
   make python-locks-write
   ```

   This invokes `scripts/ci/check_python_dependency_locks.py write` with the
   reviewed
   `uv` release. It compiles each lock target in a temporary directory, writes
   the SHA-256 fingerprint header, and verifies all locks.

   The fingerprint (`# vmafx-input-sha256:`) covers the compile arguments and
   every input file byte for byte, with one exception: in a `pyproject.toml`
   input, the `version = ...` line of the `[project]` table is left out
   ([ADR-1344](../adr/1344-lock-fingerprint-ignores-project-version.md)).
   release-please rewrites that line on every release PR, and the project's
   own version never changes what the resolver picks. A `version` key in any
   other table, and every dependency change, still makes the lock stale.

3. **Verify locally**:

   ```bash
   make python-locks-check
   ```

4. **Verify package Python floors**:

   Declared `requires-python` floors in tracked `pyproject.toml` files must
   honestly reflect the minimum Python version required by the package's
   direct dependencies and all optional extra groups
   ([ADR-3335](../adr/3335-python-floors-match-dependencies.md)).

   ```bash
   make python-floors-check
   ```

   The verification script `scripts/ci/check_python_floors.py` verifies this
   property by compiling each tracked package's requirements in an isolated
   directory with all extras at its declared floor. The check is kept separate
   from `make lint` because dependency resolution requires network access.

   > [!NOTE]
   > **Resolve-proven vs run-proven gap**: While the check guarantees that the
   > dependency tree resolves without conflict at the declared floor,
   > repository CI executes test suites under Python 3.14. The declared
   > floors are resolve-proven rather than run-proven across older
   > interpreters.

## Sdist packages and PEP 517 build isolation

When pip installs a pure source distribution (`.tar.gz` sdist) under
`--require-hashes`,
its default PEP 517 build isolation attempts to spawn a temporary environment
and
download unhashed build backends (`setuptools`, `wheel`) from PyPI.

To support pure sdists (e.g. `mkdocs-minify-plugin` dependencies) securely:

1. Pinned versions of `setuptools` and `wheel` are declared in
   `docs/requirements.txt`
   and hashed into `docs/requirements-lock.txt`.
2. Installation commands must pass `--no-build-isolation`:

   ```bash
   pip install --no-build-isolation --require-hashes -r docs/requirements-lock.txt
   ```

## Enforcement and CI gates

- **Pre-commit**: `check-python-dependency-locks` runs on commits touching Python
  manifests, lock files, workflows, Dockerfiles, setup scripts, Makefile, or
  Markdown files (excluding the dated records listed under the scanner below).
- **Guide uv version echo scanner**: `check_python_dependency_locks.py check`
  scans Markdown guides outside the dated records (`CHANGELOG.md`, `changelog.d/`,
  `docs/changelog-archive/`, `docs/research/`, `docs/state.md`, `docs/rebase-notes.md`,
  `docs/rebase-notes.d/`, `docs/adr/`) and refuses lines echoing the uv version: `uv_version` or
  `vmafx-uv-version` within 40 characters of a version (with optional leading `v`, e.g. `vX.Y.Z` or
  `X.Y.Z`) in either order, and `uv` directly followed by a version pin in prose or code
  (`uv X.Y.Z`, `uv vX.Y.Z`, `uv==X.Y.Z`, `uv@X.Y.Z`, `pinned uv X.Y.Z`, or a quoted `uv` before a quoted version).
  Soft-wrapped two-line echoes across a newline are a known gap.
- **Install-surface scanner**: executable pip calls and literal
  `session.install(...)` calls in `noxfile.py` must reference a manifest-owned
  lock exactly. Dynamic Nox arguments and unmanifested requirement paths fail
  closed. Plain and annotated aliases plus literal `getattr(session, "install")`
  aliases stay in the same scan.
- **Co-install pin agreement**: when one pip command, or one literal
  `session.install(...)` call in `noxfile.py`, installs two or more hash locks
  with repeated `-r` options, every package those locks share must have the
  same pinned version in each of them. pip resolves all requirement files of
  one command together, so two different pins stop the install with
  `ResolutionImpossible` (issue 3788: `package-build.txt` pinned `packaging`
  26.3 and `twine.txt` pinned 26.4 in the release wheels dry run). A package
  pinned per environment marker counts as all of its pinned versions. When two
  locks pin the same several versions, each version must carry the same marker
  in both, compared as text with whitespace collapsed; reversed markers would
  pick different versions on one platform, so any other marker pairing fails.
  One shared version agrees under any markers.
- **Workflow checkout-order scanner**: repo-local requirements, packages, helper
  scripts and local actions must follow an unconditional root checkout pinned to
  a full commit SHA. Without PyYAML, the fallback parser accepts only its
  audited
  block-style subset (including simple quoted `jobs`, job-id and `steps` keys)
  and rejects inline/flow-style mappings instead of treating an unparsed
  workflow as empty.
- **CI Impact Planner**: changes to `requirements/` trigger the `python` CI lane
  in `.github/ci-impact.json`.
- **Bot PR exemption**: automated Renovate and Dependabot PRs updating the exact
  dependency allowlist are classified as dependency-only. Generic basename-wide
  `*.in` or `manifest.json` matching is forbidden, so source templates such as
  `core/include/libvmaf/version.h.in` remain fully gated.
- **Renovate configuration**: `renovate.json` proposes updates against the
  source inputs (`.in`, `pyproject.toml`, `docs/requirements.txt`) and ignores
  compiled lock files. Exact `additional_dependencies` pins in Python
  pre-commit hooks for packages in `requirements/locks/tooling-tests.txt`
  mirror that lock, so a `pre-commit-python` rule in `renovate.json` disables
  Renovate's pre-commit manager for them and leaves updates to lock refreshes.
  `test_renovate_skips_lock_tied_hook_pins` in
  `scripts/ci/test_git_fixture_isolation.py` enforces this rule. Until the
  lock writer moves these pins (issue 3656), a pull request that moves a
  lock-tied version must update the matching hook pins in
  `.pre-commit-config.yaml` in the same pull request, or
  `test_renovate_skips_lock_tied_hook_pins` fails.
