- **APT fetches retry for about 13 minutes instead of 7 seconds.** Every
  index refresh, and every install that already carried a retry option, now
  passes `-o Acquire::Retries=30`, so a mirror answering 503 no longer fails
  a dev image build within seconds (the merge queue stalled on such failures
  on 2026-12-09). `APT_ACQUIRE_RETRIES` in
  [`test_fail_closed_ci.py`](scripts/ci/test_fail_closed_ci.py) pins the
  value, and the refresh contract refuses any other count.
  [`test_apt_retry_window.py`](scripts/ci/tests/test_apt_retry_window.py)
  runs apt against a loopback mirror that answers 503: 30 failures still
  refresh, 31 fail and name the file (ADR-3660).
  Affected workflow steps get 14 extra minutes each, with matching job budget
  increases and a 19-minute step floor enforced by the
  [job timeout budget checker](scripts/ci/check_job_timeout_budget.py).
