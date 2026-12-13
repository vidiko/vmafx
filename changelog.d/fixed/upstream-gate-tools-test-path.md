- **The upstream push gate counts `libvmaf/tools/test/` as a test directory for C04.** Upstream
  Netflix/vmaf keeps the tests of the `vmaf` tool there, so a branch that added one beside a
  `libvmaf/tools/` change still needed a C04 self-review reason
  ([`upstream_push_gate.py`](scripts/dev/upstream_push_gate.py)). A `libvmaf/tools/` source change
  without any test still fails C04
  ([`test_upstream_push_gate.py`](scripts/dev/tests/test_upstream_push_gate.py)).
