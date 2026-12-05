<!-- markdownlint-disable MD013 MD060 -->
# ADR-3651: Return the Go binding's ABI version from a function, not constants

- **Status**: Accepted
- **Date**: 2026-12-05
- **Deciders**: lusoris
- **Tags**: `ci`, `framework`, `release`

## Context

The Go binding in `pkg/vmafx/` is generated from `core/api/vmafx.toml` by
`scripts/codegen/vmafx_api/emit_go.py` ([ADR-1852](1852-vmafx-api-redesign.md)).
Until this ADR, the generator wrote the manifest's ABI version as three exported
Go constants, `ABIVersionMajor`, `ABIVersionMinor` and `ABIVersionPatch`.

The `Go API Compatibility` job (`.github/workflows/praetor-api.yml`, which runs
`tools/apicompat/gate/main.go` with the pinned `go-apidiff` checker) counts a
changed constant value as an incompatible change. Pre-1.0, the gate's `auto`
policy rejects an incompatible change unless the pull request carries a
breaking marker (`!`) and a `Migration:` footer.

The patch value had stayed at 14 since the Go binding landed, so pull request
3329 was the first ABI bump to reach the gate: job `143477349555` rejected it
with `ABIVersionPatch: value changed from 14 to 15`. With constants, every
later ABI bump, including additive ones, would hit the same rejection, and the
gate's exception list covers only modules that do not build, not single
symbols.

The only in-repository users of the constants were the two comparisons in
`pkg/vmafx/api_test.go`; `git grep` found no other caller.

## Decision

`emit_go.py` (`_abi_and_enums`) emits a function:

```go
func BindingABIVersion() (major, minor, patch uint32)
```

It returns the manifest's ABI version as literals. A function's return values
are not part of its signature, so an ABI bump no longer changes the Go API the
gate compares. The three constants are removed once, in one pull request that
carries `!` and a `Migration:` footer.

The function is named `BindingABIVersion`, not `ABIVersion`, because
`ABIVersion()` already exists in the generated file as the runtime query of the
loaded library (it calls `vmafx_abi_version()` through cgo). The two together
give the same check as the C header:
[Language bindings](../api/vmafx/bindings.md#checking-the-abi-version).

## Alternatives considered

| Option | Pros | Cons | Why not chosen |
|---|---|---|---|
| Generator emits `BindingABIVersion()` instead of constants (chosen) | One Go API break, carried once with `!` and `Migration:`; later ABI bumps pass the gate unchanged; the gate's constant rule stays strict for every other constant; the fix stays in this repository | Binding users replace three constants with one call; a pre-1.0 minor version bump; the value can no longer feed Go constant expressions | Chosen |
| Gate allowance for version constants declared in the manifest (engine change) | No change for binding users | Needs an engine change and release; an allowance broad enough to cover these constants can hide a real constant break elsewhere | Wider blast radius than the problem, and outside this repository's release cycle |
| Every ABI-bumping pull request carries `!` and `Migration:` | No code change | A breaking entry and a minor version bump for every ABI bump, including additive ones; the changelog would call compatible releases breaking; every contributor who bumps the ABI pays the cost | Records breaks that are not breaks |

## Consequences

- **Positive**: an ABI bump in `core/api/vmafx.toml` regenerates
  `pkg/vmafx/api_gen.go` with new literals and passes `Go API Compatibility`
  without a breaking marker. Measured in a scratch clone with the gate's
  `auto` policy: master to this change, exit 0 with the removal reported
  against the breaking commit; this change to a simulated 0.1.15 bump, exit 0;
  the control, master to the same simulated bump, exit 1 with
  `ABIVersionPatch: value changed from 14 to 15`.
- **Negative**: Go code that used `ABIVersionMajor`, `ABIVersionMinor` or
  `ABIVersionPatch` stops compiling and has to call `BindingABIVersion()`.
  Code that used them in a constant expression has to compute the value at
  run time.
- **Neutral / follow-ups**: the generator test suite
  (`scripts/codegen/tests/`) and `vmafx-api.py --check` cover the
  emitted text. Pull request 3329 takes the ABI bump to 0.1.15 after this
  change lands.

## References

- [ADR-1852](1852-vmafx-api-redesign.md): the manifest and the generated bindings.
- `tools/apicompat/gate/main.go`: the gate's policies and exception list.
- `pkg/vmafx/api_gen.go`: `BindingABIVersion()` and the runtime `ABIVersion()`.
- Source: `req` (popup answer `vmafx-go-api-abi-const-gate-20261202`, 2026-12-05, Go binding ABI version, paraphrased): change the vmafx generator to emit a function, rather than add an engine allowance or mark each ABI bump as breaking.
