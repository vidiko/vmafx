---
paths:
  - scripts/ci/osv-lockfile-gate.py
  - scripts/ci/tests/test_osv_lockfile_gate.py
  - scripts/ci/test_security_workflow_contract.py
  - osv-scanner.toml
  - .github/workflows/security-scans.yml
invariant: Fail closed on findings, missing locks/pins, bad JSON; canary keeps empty config; scanner pin from build-config.env.
area: gates
---
<!-- markdownlint-disable MD013 MD060 -->
# Python lock vulnerability gate (`osv-lockfile-gate.py`)

- Fail closed: exit `1` on unignored advisory findings; exit `2` on scan gaps, malformed JSON reports or package rows (non-list `vulnerabilities`, missing/empty `name`, `version` or advisory `id`), contradictory scanner exit codes, or any `osv-scanner` exit outside `{0, 1}`.
- Complete lock and pin coverage: every requested lock and every exact `name==version` pin in each lock (PEP 503 normalized on both sides; comments, blank lines, `--hash` continuations, `;` markers ignored) must appear in JSON report; omitted lock or pin -> gap -> exit `2`.
- Canary config isolation: `.github/workflows/security-scans.yml` canary step writes empty `${RUNNER_TEMP}/canary-osv-scanner.toml` and passes `--scanner-config`, keeping canary independent of `[[IgnoredVulns]]` in `osv-scanner.toml`; real gate step keeps default `osv-scanner.toml`.
- Pinned scanner: `OSV_SCANNER_VERSION` and `OSV_SCANNER_SHA256` come from `build-config.env`; workflow verifies SHA-256 before execution, local version mismatch emits warning on `stderr`.
