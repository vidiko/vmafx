- **JSON models accept 480 and 720 as `conversion_target` display resolutions** (short-side
  scaling targets), matching upstream Netflix/vmaf model grammar
  ([`read_json_model.c`](core/src/read_json_model.c),
  [`test_model.c`](core/test/test_model.c)). Ported from upstream Netflix/vmaf commit
  3e3ccd9c690d (upstream-watcher issue #3861).
