- Tests: the installer signal-cleanup test failed when a hook or launcher
  started it with SIGINT ignored, because the child shell inherited the
  ignored signal and could not trap it. The test now gives its child shell
  the default SIGINT handling for the run and restores the inherited setting
  afterwards.
