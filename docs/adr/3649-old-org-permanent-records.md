<!-- markdownlint-disable-next-line MD013 -->
# ADR-3649: Keep the rename notice and state ledger history as permanent old-organisation records

- **Status**: Accepted
- **Date**: 2026-12-03
- **Deciders**: lusoris
- **Tags**: `ci`

## Context

The old organisation reference checker has 20 lines carrying the inline
marker. [ADR-3642](3642-old-org-exception-renewal.md) renewed the marker
rule through 2026-12-11. After that date the checker reports marked
references even when their spelling is part of a permanent record.

## Decision

- Keep the dated rename notice in the eight agent instruction files. A permanent
  exception accepts the complete notice in those files.
- Keep the former Pages host in dated state ledger rows. Extend the ledger's
  permanent image-name exception to cover that host.
- Keep the provenance checker's historical changelog anchors and its test
  fixtures byte for byte at runtime. Split the former organisation name in
  Python source using the existing test convention.

Remove the markers from these 18 lines. The Pelorus interoperability guide
keeps its two markers until the next Pelorus re-pin.

## Alternatives considered

| Option | Verdict | Reason |
| --- | --- | --- |
| Renew the markers every ten days | Rejected | These records do not change. |
| Permanently allow both provenance files in full | Rejected | A future live reference in either file would go undetected. |
| Split the former name everywhere | Used only for checker data and test fixtures | The source convention preserves runtime text. The notice and ledger record keep their original wording in Markdown. |

## Consequences

The notice and ledger history survive the expiry date. The scanner still
checks both provenance files and reports the Pelorus pins after the dated
exception expires.

## References

- [ADR-3642](3642-old-org-exception-renewal.md)
- `scripts/ci/check-old-org-refs.py` (`EXCEPTIONS` and `MARKER_RULE`)
- `scripts/ci/tests/test_check_old_org_refs.py`
  (`test_rename_notice_is_permanent`, `test_state_pages_host_history`,
  `test_provenance_files_are_clean`)
