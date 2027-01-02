- **Frame submission:** After a rejected first pair, callers can
  [retry the same frame index](core/test/test_vmafx_frame_input.c) with
  corrected dimensions, including when a model converts colours. A rejected
  frame no longer changes the accepted buffer type or leaves a new
  [conversion context](core/test/test_read_pictures_convert.c) behind.
  Closing a [picture pool](core/test/test_picture_pool_error_paths.c) wakes
  every thread that still waits for a picture, and a converter that fails to
  close [stays open](core/test/test_conversion_context_close.c) for a retry.
