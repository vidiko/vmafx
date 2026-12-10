<!-- markdownlint-disable MD013 MD025 MD060 -->
# ADR-3660: Retry APT fetches for thirteen minutes and build two merge groups at once

- **Status**: Accepted; supersedes in part [ADR-3537](3537-apt-update-fail-closed.md) (the retry count: exactly 30 instead of any positive value)
- **Date**: 2026-12-10
- **Deciders**: Project maintainer
- **Tags**: ci, build, docker, fork-local

## Context

The `master` merge queue merged nothing from 2026-12-09 01:35Z into the night of 2026-12-10. On queue group `pr-3798-948ed23ebba2`, the three Ubuntu dev image builds (`docker/dev/ubuntu-26.04*.Dockerfile`, workflow `dev-container-build.yml`) failed between 22:34Z and 23:13Z with `E: Failed to fetch https://snapshot.ubuntu.com/... 503 Service Unavailable`: one on a `.deb`, one on a `noble/universe` `Packages` index, one on another `.deb`. The required-checks aggregator then reported `invalid ubuntu-dev-images gate state selected=true work=failure`, and the queue rebuilt every group behind the failed one.

Every APT index refresh in the tree carried `apt-get --error-on=any -o Acquire::Retries=3 update` ([ADR-3537](3537-apt-update-fail-closed.md)). In apt 3.2.1, the version in the pinned `ubuntu:26.04` base, the default for `Acquire::Retries` is already 3 (`apt-pkg/acquire-item.cc` line 787), and retry `n` waits `1 << n` seconds capped by `Acquire::Retries::Delay::Maximum`, default 30 (`apt-pkg/acquire-worker.cc` lines 700-724). Three retries therefore give a file 1 + 2 + 4 = 7 seconds. apt retries a 503 only when the answer carries a body (`methods/basehttp.cc` lines 892-913), which the snapshot service's 503 pages do. The snapshot service answered 503 for 13 minutes in the morning of 2026-12-09 and for at least 39 minutes in the evening.

The same group also showed the cost of five speculative groups. The queue built five groups at once (`max_entries_to_build: 5`), each about 169 jobs, on an organisation pool of 60 concurrent jobs. The 155 jobs of group `pr-3798-948ed23ebba2` that started waited a median of 60.4 minutes for a runner (p90 130, maximum 160.2), which stretched the window in which a mirror outage could hit a group.

## Decision

- Every APT index refresh and every install that already carries an inline retry option passes `-o Acquire::Retries=30`. With the default delay cap of 30 seconds, a file is retried for 1 + 2 + 4 + 8 + 16 + 25 × 30 = 781 seconds, about 13 minutes.
- `APT_ACQUIRE_RETRIES = 30` in `scripts/ci/test_fail_closed_ci.py` is the one place the value lives. The ADR-3537 contract refuses a refresh whose last `Acquire::Retries` is any other value (3, 31 or 030 included), and the tidy-lane rule in `scripts/ci/tests/test_fetch_connect_retry.py` imports the same constant.
- `scripts/ci/tests/test_apt_retry_window.py` plants a failing mirror. A loopback repository (`scripts/lib/http_stand_in.py`, which gains an `unlisted_status` for files a repository lacks) answers 503 to `InRelease` N times. With the pinned count, 5 and 30 failures still refresh; 31 failures fail with exit status 100 and name the `InRelease` URL and the 503; the old count of 3 fails after 5 failures.
- The queue builds at most two groups at once: `max_entries_to_build: 2` in `.github/repository-security-policy.json`, with `max_entries_to_merge` still 5. The maintainer applies the rendered ruleset through the API and reads it back.

## Alternatives considered

| Option | Pros | Cons | Why not chosen |
| --- | --- | --- | --- |
| One APT policy file (`Acquire::Retries "30"`) copied into every image, inline counts removed | One configuration file per image | Rewrites the ADR-3537 contract and about 40 files, and supersedes an open contributor pull request that adds inline counts to the installs | Rejected: larger change for the same window |
| Raise the inline literal to 30 and pin it to one checked constant | Keeps the ADR-3537 contract shape; one constant; the planted test proves the window | Installs without an inline option keep apt's default 3 until that contributor pull request lands | Chosen |
| A hand-written retry loop around `apt-get` | Could retry whole commands | A second retry mechanism next to apt's own backoff; partial state between attempts | Rejected |
| Build 1, 2 or 5 merge groups at once | 1 never wastes a speculative build; 5 overlaps the most work | 1 serialises the queue behind every slow group; 5 measured a 60-minute median runner wait | 2 chosen: one group can build while the one ahead finishes |

## Consequences

- **Positive**: An index refresh rides out about 13 minutes of 503 per file, and the planted test fails by name if the count or apt's retry behaviour changes. Fewer groups compete for the runner pool, so a group spends less time exposed to a mirror outage.
- **Negative**: A full outage longer than the window still fails the build, now after about 13 minutes per file instead of 7 seconds. Installs without an inline option keep the 7-second window until the contributor pull request that adds the option lands on 30. With two groups building, a queue of more than ten entries waits for a group slot.
- **Neutral / follow-ups**: The dev image builds re-run their APT layer in every group because `docker build` runs without a layer cache; a cache keyed on the image inputs would remove most of that exposure and is a separate decision.

## References

- [ADR-3537: Fail closed and retry on APT package index refreshes](3537-apt-update-fail-closed.md).
- [ADR-3556: Trigger required checks and aggregator on merge-queue merge_group events](3556-merge-queue-merge-group.md).
- [CI overview: Merge queue](../development/ci.md#merge-queue).
- apt 3.2.1 sources: `apt-pkg/acquire-item.cc` line 787, `apt-pkg/acquire-worker.cc` lines 700-724, `methods/basehttp.cc` lines 892-913.
- Source: maintainer decisions (paraphrased; vmafx-apt-retry-policy-shape-20261210 and vmafx-merge-queue-build-bound-20261210, 2026-12-10, apt retry window and merge-queue build bound): keep the inline retry option, raise every literal to 30 and pin it to one checked constant with a planted 503 test; build two merge groups at once and merge up to five per group.
