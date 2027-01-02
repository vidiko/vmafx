- **Windows CLANG64 builds:** the stack-alignment check now understands the text of
  `llvm-objdump`. It reported frames that clang had realigned as unsafe. A frame
  without realignment is still an error, also when the function masks another
  register, such as a loop bound. An aligned pointer that GCC keeps in `%rbp` is
  accepted. The tests are in
  [`test_win64_stack_alignment.py`](scripts/ci/test_win64_stack_alignment.py).
