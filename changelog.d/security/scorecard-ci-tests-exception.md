- **The open Scorecard finding `CI-Tests` has a dated exception.** Every merged
  pull request passes the required checks, but Scorecard reads only the first 30
  check suites of a head, and a head pushed as a draft fills them with skipped
  runs. The entry ends on 2027-04-24
  ([`exceptions.yaml`](exceptions.yaml)).
