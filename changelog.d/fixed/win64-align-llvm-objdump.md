- **Windows CLANG64 builds:** the stack-alignment check now understands the text of
  `llvm-objdump`. It reported frames that clang had realigned as unsafe. A frame
  without realignment is still an error. The tests are in
  [`test_win64_stack_alignment.py`](scripts/ci/test_win64_stack_alignment.py).
