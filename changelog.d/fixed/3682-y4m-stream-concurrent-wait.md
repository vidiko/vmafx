- **Decode:** a read of a decoded stream that `Close` interrupts now returns
  `io.ErrClosedPipe`, as later reads do, instead of a decoder failure
  ([test](pkg/y4mdecode/y4mdecode_test.go), issue 3682).
