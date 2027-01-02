# Dependency advisories

This page covers how a security advisory against a third-party dependency is
triaged. Vulnerabilities in VMAFx's own code are reported through
[SECURITY.md](https://github.com/vidiko/vmafx/blob/master/SECURITY.md).

## Where advisories show up

- **Python:** the dependency dashboard (issue #941, Renovate) lists OSV
  advisories against a declared dependency. It lists one entry per package that
  declares the dependency. Advisories against a pin that only a hash lock
  carries come from the Python lock gate below, in the `Security` workflow
  (`OSV Lockfiles` job) and `make osv-lockfile-gate`.
- **Go:** the Go vulnerability database, through the govulncheck gate below,
  in the `Go CI` workflow and `make govulncheck`.

## Triage, in order

1. **A fixed release exists.** Update to it. Renovate opens the pull request;
   it lands like any dependency update.
2. **No fixed release, and the dependency is not needed where it is
   declared.** Remove it from that package. torch is the standing example: it
   may appear only in the two training environments (`ai/`,
   `tools/ensemble-training-kit/`), and `scripts/ci/check-torch-scope.py` fails
   when any other package names a torch-family distribution in any dependency
   group, or when one of its locks resolves one
   ([ADR-1886](../adr/1886-torch-training-environments-only.md)).
3. **No fixed release, and the dependency is needed.** Record an
   [OpenVEX](https://github.com/openvex/spec/blob/main/OPENVEX-SPEC.md)
   statement under `security/vex/`. A `not_affected` statement names one of
   the specification's five justifications and an `impact_statement` with the
   evidence: which function the advisory concerns, and where the code does not
   reach it. `scripts/ci/tests/test_openvex_documents.py` rejects a malformed
   document.
4. **The code is affected.** Fix or mitigate it under the timelines of
   SECURITY.md, and record the statement as `affected` with an
   `action_statement`.

Re-read a statement when the dependency publishes a fix, or when our code
starts to call an affected function.

## Current statements

| Document | Dependency | Advisories | Products | Status |
| --- | --- | --- | --- | --- |
| `security/vex/go.openvex.json` | golang.org/x/crypto v0.57.0 | GO-2026-5932 (the deprecated `openpgp` packages; no fixed version) | vmafx Go module | `not_affected`, `vulnerable_code_not_present`: no vmafx binary compiles an `openpgp` package |
| `security/vex/go.openvex.json` | go.opentelemetry.io/otel/exporters/otlp/otlptrace v1.48.0 | [GHSA-fjhj-hvgg-j937](https://github.com/open-telemetry/opentelemetry-go/security/advisories/GHSA-fjhj-hvgg-j937) (OTLP retry budget; the base module is affected through v1.2.0 only, the OSV record has no upper bound) | vmafx Go module | `not_affected`, `vulnerable_code_not_present`: v1.48.0 of this module has no retry code, and the exporter modules that have it are at their fixed versions; the `osv-scanner.toml` entry ends on 2027-04-30 and is removed when the record is corrected |
| `security/vex/pillow.openvex.json` | Pillow 13.0.0 | [GHSA-rr9w-vmjp-9cg9](https://github.com/python-pillow/Pillow/security/advisories/GHSA-rr9w-vmjp-9cg9) (`ImageMath` integer division or modulo; patched in 13.1.0, which was not published on 2026-12-22) | vmaf (`python/`), vmaf-train (`ai/`), vmaf-tune | `not_affected`, `vulnerable_code_not_in_execute_path`: no VMAFx source calls `ImageMath`, and among the scanned locked packages only Pillow itself names it (the document lists what was not scanned); the `osv-scanner.toml` entry ends on 2027-01-16 and is removed with the update to 13.1.0 |
| `security/vex/torch.openvex.json` | torch 2.14.1 | PYSEC-2025-189, -190, -192 to -197, -210 (no fixed release in OSV) | vmaf-train (`ai/`), vmaf-ensemble-training-kit | `not_affected`: no profiler, RNN, TorchScript loading or eager-quantized modules in the training code; `torch.jit.script` and the CUDA allocator never receive adversary input |

## The Go gate

`scripts/ci/govulncheck-gate.py`
([ADR-1899](../adr/1899-govulncheck-symbol-gate-openvex.md)) runs govulncheck
(`GOVULNCHECK_VERSION` in `build-config.env`) at symbol level and judges each
advisory by its most specific finding:

| Finding | Gate |
| --- | --- |
| vmafx calls a vulnerable symbol | fails: update the module or stop calling it |
| a package of the advisory is imported, nothing calls it | fails unless `go.openvex.json` has a `not_affected` statement whose justification says why the code cannot be reached (`vulnerable_code_not_in_execute_path`, `vulnerable_code_cannot_be_controlled_by_adversary`, `inline_mitigations_already_exist`) |
| only the module is required | fails unless `go.openvex.json` has any `not_affected` statement |
| govulncheck did not complete | exit 2, never a pass |

Run it with `make govulncheck`. It needs network access (the govulncheck
module and the vulnerability database) and a C compiler for cgo's type
information, but no libvmaf build: nothing is linked.

A module that calls `golang.org/x/text/language.ParseAcceptLanguage` at
`golang.org/x/text` v0.3.7 fails it with
`GO-2022-1059: vmafx calls golang.org/x/text/language.ParseAcceptLanguage`
(govulncheck v1.8.0, 2026-10-05). Without `go.openvex.json` the repository
fails it with `GO-2026-5932: module golang.org/x/crypto has no not_affected
statement`.

### Code the Go build does not need

An advisory against a package nothing uses is cheapest to close by dropping
the package from the build (step 2 above). `go mod why -vendor <package>`
names the import chain from vmafx code; without `-vendor` it also follows the
tests of other modules. On 2026-10-05 it showed that `golang.org/x/crypto/md4`
(NTLM SMTP authentication in a mail client) and `golang.org/x/crypto/argon2`
(a password-hashing helper) reached the binaries only because three files took
the golusoris `HTTP` and `Core` bundles from its root package, which imports
every module golusoris has. `internal/app/bootstrap` now composes the modules
vmafx uses as `bootstrap.Core` and `bootstrap.HTTP`; both packages and 59
modules, the mail client and the helper among them, left the build
([ADR-1899](../adr/1899-govulncheck-symbol-gate-openvex.md)). Do not import
the golusoris root package again; take its sub-packages.

## The Python lock gate

`scripts/ci/osv-lockfile-gate.py` scans every hash lock that
`requirements/locks/manifest.json` names with osv-scanner
(`OSV_SCANNER_VERSION` and `OSV_SCANNER_SHA256` in `build-config.env`) and the
repository's `osv-scanner.toml`. It exists because Renovate never sees those
pins: `renovate.json` lists `requirements/locks/*.txt` and `**/*-lock.txt` in
`ignorePaths`, and its vulnerability alerts cover declared dependencies only.
`filelock` 4.2.7, a pin no package declares, carried 30 advisories into nine
locks until the master Scorecard run counted them; the gate reports each of
those nine locks with all 30 advisory ids.

| Result | Gate |
| --- | --- |
| no lock has an unignored advisory finding (an advisory ignored in `osv-scanner.toml` can stay in a lock) | exit 0, `OK (N locks, no known vulnerability)` |
| a lock has an unignored advisory finding | exit 1, one line per lock and package with the advisory ids |
| osv-scanner exits with anything but 0 or 1, prints no JSON report or a malformed package row, leaves a lock or one of its exact pins out of the report, reads no package from a lock, or reports findings that contradict its exit code | exit 2, never a pass |

A scanner that is not the pinned version still runs, and the gate names it:
`osv-scanner X runs instead of the pinned Y (build-config.env)`.

Run it with `make osv-lockfile-gate`. It needs osv-scanner on `PATH` (or in
`OSV_SCANNER`) and network access to the OSV database. To scan chosen locks
(the Make target forwards no arguments), run
`python3 scripts/ci/osv-lockfile-gate.py --lock <path>`; `--lock` is repeatable
and a path given more than once is scanned once.

The `OSV Lockfiles` job installs the pinned release binary, checks its SHA-256,
and then runs the gate twice. The first run is a canary: a lock in
`RUNNER_TEMP` that pins `filelock==4.2.7` must exit 1 with an empty
`--scanner-config`, so a scanner, database or parser change that stops
reporting it turns the job red instead of the real run passing on nothing. The
second run scans the manifest locks.
`scripts/ci/test_security_workflow_contract.py` keeps the step order, the pin
and checksum check, and the job's `# required-aggregator` marker;
`scripts/ci/check-aggregator-names.sh` keeps that name in the aggregator's
required list.

### Moving one pin in every lock

When an advisory has a fixed release, upgrade that package in place:

```bash
python3 scripts/ci/check_python_dependency_locks.py write --upgrade-package filelock
```

`--upgrade-package` (repeatable) regenerates only the locks that pin the
package. Each one starts from its current content and moves the named packages,
plus any pins their new releases require, while other compatible pins stay,
through the manifest's `compile_args` and the pinned uv (`uv_version` in the
manifest), so the header stamp stays current. A package that no lock pins is
refused. An exact pin in a lock's input file still wins: uv keeps that version,
so the lock does not move. When an input under `requirements/locks/` pins the
package (for example `nox==2026.10.20` in `requirements/locks/nox.in`), change
that pin to the fixed release first, then run the command. On 2026-12-06 this
command reproduced the `filelock` 4.3.3 bump byte for byte: the same nine locks,
and `make python-locks-check` passes.

Editing an input that other locks share leaves those locks stale when they do
not pin the package: their source fingerprint covers the edited file, but the
selective command skips them, so its closing check reports a stale source
fingerprint. For example, `ai/pyproject.toml` pins `jsonschema==4.26.0` and
feeds both `ai/requirements-dev-lock.txt`, which pins `jsonschema`, and
`ai/requirements-runtime-lock.txt`, which does not. In that case run
`make python-locks-write` instead. It regenerates every lock from its inputs
without keeping the current pins, so other packages can move too: review the
lock diff before you commit it.

When no fixed release exists, follow the triage above: record the statement
under `security/vex/`, and add an `[[IgnoredVulns]]` entry with `id`,
`ignoreUntil` and `reason` to `osv-scanner.toml`, which the gate reads, so the
gate stops failing until the date the entry names. Never skip or disable the
gate step to get past an advisory; the `[[IgnoredVulns]]` entry with its
OpenVEX statement is the only accepted path. The canary scans with an empty
scanner config via `--scanner-config` (while the gate step keeps the default
`osv-scanner.toml`), so an accepted ignore of the `filelock` 4.2.7 advisories
in `osv-scanner.toml` never turns the canary red. With osv-scanner 2.7.1
(2026-12-06) against a config with entries for all 30 `filelock` 4.2.7 ids,
the planted lock moves from exit 1 to exit 0; entries for 29 of them leave
exit 1 and the one id that is left.

## Checking a change locally

```bash
python3 scripts/ci/check-torch-scope.py
python3 -m unittest scripts/ci/tests/test_check_torch_scope.py scripts/ci/tests/test_openvex_documents.py
make osv-lockfile-gate
python3 -m pytest scripts/ci/tests/test_osv_lockfile_gate.py scripts/ci/tests/test_python_dependency_locks.py
```

The check also runs as the `check-torch-scope` pre-commit hook, and the
`Lint` workflow (`lint-and-format.yml`) runs every pre-commit hook.
