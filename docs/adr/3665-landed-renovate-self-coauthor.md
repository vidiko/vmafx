# ADR-3665: Strip Renovate's own co-author line on landed commits

- **Status**: Accepted
- **Date**: 2026-12-23
- **Deciders**: Operator
- **Tags**: `ci`

## Context

Renovate pull requests land through the forge's own auto-merge and the merge
queue. The message armed on the pull request holds the sign-off only. When the
queue writes the squash commit, GitHub adds a `Co-authored-by:` line that names
the commit author again. Master commits `85d1ef3f5a` (PR #3923) and `096cc3f9b9`
(PR #3922) carry it:

```text
Signed-off-by: renovate[bot] <29139614+renovate[bot]@users.noreply.github.com>
Co-authored-by: renovate[bot] <29139614+renovate[bot]@users.noreply.github.com>
```

`scripts/ci/check-dco.py --landed` refuses every `[bot]` co-author, so
`.github/workflows/landed-commit-messages.yml` turned red on master after each
such landing (run 51297234198).
[ADR-3624](3624-landed-release-bot-self-coauthor.md) solved the same case for
the release bot and widened no other identity.

## Decision

In `--landed` mode, when the commit author is exactly
`renovate[bot] <29139614+renovate[bot]@users.noreply.github.com>` (email
compared in lower case), drop the one line that equals
`Co-authored-by: <that author>` before the attribution check. Spaces before and
after the line are ignored, and it may stand anywhere in the message. It must
occur exactly once. `SELF_COAUTHOR_LINES` in `scripts/ci/check-dco.py` maps each
accepted author to its line: the release bot and Renovate, nothing else.

Everything else stays refused: a second self line, another bot, a coding tool, a
line that differs in case, inner spacing or account number, and the line on a commit
by another author. The release-bot line on a Renovate commit still needs an
[ADR-3555](3555-intel-neo-lock-file.md) or
[ADR-3560](3560-python-lock-refresh.md) path grant.

## Alternatives considered

| Alternative | Benefit | Cost |
| --- | --- | --- |
| Apply the ADR-3624 rule to Renovate (chosen) | Same rule and same proof as the release bot; updates land as before | Landed mode accepts one more bot identity |
| Turn `platformAutomerge` off so the squash helper writes the message | No change to the check | Not shown that the queue then omits the line; every update waits for a helper run |

## Consequences

**Positive:** A Renovate landing no longer turns the landed-commit check red.

**Negative:** One more author identity is listed in the check. The check trusts
the commit's author field, which any committer can set; this is the same trust
ADR-3624 places in it, and it lets through only the line that names that author.

**Neutral:** Commits already on master are not rewritten. The check judges only
the commits of each push, so the earlier red runs stay as history.

## References

- [ADR-3389](3389-landed-commit-message-gate.md): landed commit message gate.
- [ADR-3624](3624-landed-release-bot-self-coauthor.md): the same rule for the
  release bot.
- `scripts/ci/tests/test_check_dco_landed.py`:
  `test_renovate_self_coauthor_passes`,
  `test_renovate_other_trailers_stay_refused`.
