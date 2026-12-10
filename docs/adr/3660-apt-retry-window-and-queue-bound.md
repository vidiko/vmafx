<!-- markdownlint-disable MD013 MD025 MD060 -->
# ADR-3660: Retry APT fetches for thirteen minutes and build two queued pull requests at once

- **Status**: Accepted; supersedes in part [ADR-3537](3537-apt-update-fail-closed.md) (the retry count: exactly 30 instead of any positive value)
- **Date**: 2026-12-10
- **Deciders**: Project maintainer
- **Tags**: ci, build, docker, fork-local

## Context

The `master` merge queue merged nothing from 2026-12-09 01:35Z into the night of 2026-12-10. On queue ref `pr-3798-948ed23ebba2`, the three Ubuntu dev image builds (`docker/dev/ubuntu-26.04*.Dockerfile`, workflow `dev-container-build.yml`) failed between 22:34Z and 23:13Z with `E: Failed to fetch https://snapshot.ubuntu.com/... 503 Service Unavailable`: one on a `.deb`, one on a `noble/universe` `Packages` index, one on another `.deb`. The required-checks aggregator then reported `invalid ubuntu-dev-images gate state selected=true work=failure`, and the queue rebuilt the entries behind the failed pull request.

Every APT index refresh in the tree carried `apt-get --error-on=any -o Acquire::Retries=3 update` ([ADR-3537](3537-apt-update-fail-closed.md)). In apt 3.2.1, the version in the pinned `ubuntu:26.04` base, the default for `Acquire::Retries` is already 3 (`apt-pkg/acquire-item.cc` line 787), and retry `n` waits `1 << n` seconds capped by `Acquire::Retries::Delay::Maximum`, default 30 (`apt-pkg/acquire-worker.cc` lines 700-724). Three retries therefore give a file 1 + 2 + 4 = 7 seconds. apt retries a 503 only when the answer carries a body (`methods/basehttp.cc` lines 892-913), which the snapshot service's 503 pages do. The snapshot service answered 503 for 13 minutes in the morning of 2026-12-09 and for at least 39 minutes in the evening.

The queue built five queued pull requests at once (`max_entries_to_build: 5`), each with about 169 jobs, on an organisation pool of 60 concurrent jobs. The 155 jobs on `pr-3798-948ed23ebba2` that started waited a median of 60.4 minutes for a runner (p90 130, maximum 160.2). That wait extended the time during which a mirror outage could affect the build.

Merge groups also failed on AWS-hosted runners in `us-east-1` and `us-west-2` where APT reported only “Reading package lists...” and returned 0. Package installs then could not locate Ubuntu dependencies, and the LLVM installer could fall back to apt.llvm.org without the Ubuntu packages it needed. The cause remains open. The old filename filter could delete a source for `azure.archive.ubuntu.com`, or the image could start without an Ubuntu source. Both failure classes affect the same merge group and need to be handled in the same tree.

## Decision

- Every APT index refresh and every install with an inline retry option passes `-o Acquire::Retries=30`. This includes the six dev-image install commands and the four in [the Ubuntu setup script](../../scripts/setup/ubuntu.sh) copied into each image. With the default delay cap of 30 seconds, a file is retried for 1 + 2 + 4 + 8 + 16 + 25 × 30 = 781 seconds, about 13 minutes.
- The [job timeout budget checker](../../scripts/ci/check_job_timeout_budget.py) defines `APT_ACQUIRE_RETRIES = 30`. The ADR-3537 contract uses it to refuse refreshes whose last `Acquire::Retries` differs (3, 31 or 030 included). The tidy-lane check and planted mirror test use the same constant.
- [The shared APT helper](../../scripts/ci/apt-install-cached.sh) lists `/etc/apt/sources.list` and the APT source files in `sources.list.d` before filtering. It keeps files in that directory whose URI hosts are all Ubuntu archives or CI dependencies, and files with no URI. Only `http` and `https` URIs can pass. A `mirror+file:` URI, which GitHub-hosted images use for `ubuntu.sources` (`/etc/apt/apt-mirrors.txt`), passes only when the local list exists and every URI in it passes; the helper lists that file's entries with the sources. Remote mirror lists cannot be read before the refresh and are removed. It logs each removed file and its URIs and leaves the main sources file alone.
- After a successful refresh, the helper checks `apt-cache policy` for `o=Ubuntu`. On a missing index it lists sources again, waits up to 60 seconds for cloud-init if available, logs the wait status, and filters and refreshes once more. If the Ubuntu index is still missing, it lists the sources and exits 69 with “no Ubuntu package index after refresh and one retry”. The helper leaves source creation and restoration to the runner image. Both [LLVM install modes](../../scripts/ci/install-llvm.sh) use the same refresh.
- A fetch error already fails through `--error-on=any`. The empty-index recovery adds at most 60 seconds of cloud-init wait plus 781 seconds of APT retry delays, for 841 seconds (14 minutes and 1 second), below the existing 19-minute APT step floor.
- The [planted mirror test](../../scripts/ci/tests/test_apt_retry_window.py) sets `Acquire::Retries::Delay::Maximum` to 0 and counts requests to `InRelease`. The refresh succeeds after 30 failures. At 31 failures it exits with status 100 and names the `InRelease` URL and the 503. With the old count of 3, five failures prevent the refresh. The retry window follows from the count and apt's delay schedule cited in References.
- Add 14 minutes to each affected APT step cap and 14 minutes per raised step to its job cap. The checker enforces a 19-minute floor on capped APT steps, including five minutes for the install. It also requires the job cap to cover the sum of step caps. See the [job timeout budget checker](../../scripts/ci/check_job_timeout_budget.py) and [ADR-3367](3367-job-timeout-covers-step-caps.md).
- The queue builds at most two queued pull requests at once (`max_entries_to_build: 2`). The merge limit (`max_entries_to_merge: 5`) allows up to five pull requests to merge together after checks pass. The maintainer applies both values from the [repository security policy](../../.github/repository-security-policy.json) through the API and reads them back.

## Alternatives considered

| Option | Pros | Cons | Why not chosen |
| --- | --- | --- | --- |
| One APT policy file (`Acquire::Retries "30"`) copied into every image, inline counts removed | One configuration file per image | Rewrites the ADR-3537 contract and about 40 files, and supersedes an open contributor pull request that adds inline counts to the installs | Rejected: larger change for the same window |
| Raise the inline literal to 30 and pin it to one checked constant | Keeps the ADR-3537 contract shape and uses one constant. The planted test verifies the retry count, and apt's delay schedule gives the window. | Installs without an inline option keep apt's default 3 only when no earlier step wrote `80ci-retries` | Chosen |
| A hand-written retry loop around `apt-get` | Could retry whole commands | A second retry mechanism next to apt's own backoff; partial state between attempts | Rejected |
| Restore a default Ubuntu source when none is present | Could let an empty-image refresh proceed | Hides the cause before the listing shows what the runner image ships | Rejected |
| Build 1, 2 or 5 queued pull requests at once | 1 avoids speculative builds. 5 overlaps the most work. | 1 serialises builds. With 5, the measured median runner wait was 60 minutes. | 2 lets the next pull request build while the one ahead finishes. |

## Consequences

- **Positive**. The planted test verifies that a refresh succeeds after 30 failures and fails at 31. With apt's default delay schedule, those retries span about 13 minutes per file. The URI keep-list preserves the Azure Ubuntu mirror and the source listing helps distinguish a dropped source from one that was already absent. A persistent missing index stops package work with exit 69. Fewer queued pull requests compete for the runner pool at once. [Isolated APT helper tests](../../scripts/ci/tests/test-apt-install-cached.sh).
- **Negative**. A full outage longer than the window still fails the build after about 13 minutes of retry delays per file. Installs without an inline option keep apt's default 7-second window only when no earlier step in the job wrote `/etc/apt/apt.conf.d/80ci-retries`. Later installs inherit the file if present, as in [the mini-retrain job](../../.github/workflows/mini-retrain.yml). The largest job cap increase is `build.yml`'s `build-work`, from 80 to 136 minutes. With two pull requests building, the third waits for a build slot.
- **Neutral / follow-ups**. The dev image builds re-run their APT layer for every queued pull request because `docker build` runs without a layer cache. A cache keyed on the image inputs would remove most of that exposure and is a separate decision.

## References

- [ADR-3537: Fail closed and retry on APT package index refreshes](3537-apt-update-fail-closed.md).
- [ADR-3556: Trigger required checks and aggregator on merge-queue merge_group events](3556-merge-queue-merge-group.md).
- [CI overview: Merge queue](../development/ci.md#merge-queue).
- [GitHub Docs: Managing a merge queue](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/configuring-pull-request-merges/managing-a-merge-queue#managing-a-merge-queue).
- apt 3.2.1 sources: `apt-pkg/acquire-item.cc` line 787, `apt-pkg/acquire-worker.cc` lines 700-724, `methods/basehttp.cc` lines 892-913.
- Source: maintainer decisions (paraphrased; vmafx-apt-retry-policy-shape-20261210 and vmafx-merge-queue-build-bound-20261210, 2026-12-10, apt retry window and merge-queue build bound). Keep the inline retry option and pin the count to 30 with one checked constant and a planted 503 test. Build up to two queued pull requests at once and merge up to five pull requests together.
