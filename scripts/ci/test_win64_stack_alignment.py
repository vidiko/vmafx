#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Tests for ``check-win64-stack-alignment.py`` (ADR-1254).

The fixtures are real disassembly, trimmed: the ``BROKEN`` sample is the
prologue and spill sequence gcc 14.2.1 emitted for ``ssim_accumulate_avx512``
on ``x86_64-w64-mingw32`` before the fix, and ``REALIGNED`` is what the same
source produced for SysV, where gcc masks ``%rsp`` and the aligned spills are
therefore legitimate.

The ``LLVM_*`` samples are what ``llvm-objdump -d --no-show-raw-insn`` prints for
clang objects built for ``x86_64-w64-mingw32``. ``LLVM_UNREALIGNED`` is the
AVX2 one assembled again without its ``andq``.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

_SPEC = importlib.util.spec_from_file_location(
    "check_win64_stack_alignment",
    Path(__file__).with_name("check-win64-stack-alignment.py"),
)
assert _SPEC and _SPEC.loader
gate = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(gate)


# The BROKEN fixture carries four unsafe accesses: three stores and one reload.
EXPECTED_BROKEN_FINDINGS = 4

BROKEN = """
0000000000000520 <ssim_accumulate_avx512>:
 520:\tpush   %r15
 52c:\tsub    $0x2a8,%rsp
 533:\tvmovaps %xmm6,0x200(%rsp)
 721:\tvmovaps %zmm28,0x1a0(%rsp)
 72c:\tvmovaps %zmm29,0x160(%rsp)
 742:\tvmovapd %zmm31,0xe0(%rsp)
 7a0:\tvmovaps 0x1a0(%rsp),%zmm28
 7b0:\tret
"""

REALIGNED = """
0000000000004414 <ssim_accumulate_avx512>:
    4414:\tlea    0x8(%rsp),%r10
    4419:\tand    $0xffffffffffffffc0,%rsp
    441d:\tpush   -0x8(%r10)
    4500:\tvmovaps %zmm28,0x1a0(%rsp)
    4510:\tret
"""

POINTER_ROUNDED = """
0000000000000000 <a_aligned>:
   0:\tsub    $0x78,%rsp
   a:\tlea    0x3f(%rsp),%rax
   f:\tand    $0xffffffffffffffc0,%rax
  13:\tvmovapd %zmm0,(%rax)
  19:\tret
"""

FIXED = """
0000000000000520 <ssim_accumulate_avx512>:
 520:\tpush   %r15
 52c:\tsub    $0x2a8,%rsp
 533:\tvmovaps %xmm6,0x200(%rsp)
 721:\tvbroadcastss %xmm0,%zmm28
 72c:\tvmulps %zmm1,%zmm2,%zmm3
 7b0:\tret
"""

XMM_ONLY = """
0000000000000100 <saves_xmm_only>:
 100:\tsub    $0x40,%rsp
 104:\tvmovaps %xmm6,0x20(%rsp)
 10a:\tvmovaps %xmm7,0x30(%rsp)
 110:\tret
"""

LLVM_REALIGNED_32 = """
0000000000000000 <f>:
       0:      \tpushq\t%rbp
       1:      \tsubq\t$0xd0, %rsp
       8:      \tleaq\t0x80(%rsp), %rbp
      10:      \tandq\t$-0x20, %rsp
      27:      \tvmovaps\t%ymm3, 0xa0(%rsp)
      5c:      \tvmovaps\t0x60(%rsp), %ymm0
      7c:      \tretq
"""

LLVM_REALIGNED_64 = """
0000000000000000 <f>:
       0:      \tpushq\t%rbp
       1:      \tsubq\t$0x1b0, %rsp            # imm = 0x1B0
       8:      \tleaq\t0x80(%rsp), %rbp
      10:      \tandq\t$-0x40, %rsp
      2f:      \tvmovaps\t%zmm3, 0x140(%rsp)
      6d:      \tvmovaps\t0xc0(%rsp), %zmm0
      95:      \tretq
"""

LLVM_POINTER_ROUNDED = """
0000000000000000 <a_aligned>:
       0:      \tsubq\t$0x78, %rsp
       a:      \tleaq\t0x3f(%rsp), %rax
       f:      \tandq\t$-0x40, %rax
      13:      \tvmovapd\t%zmm0, (%rax)
      19:      \tretq
"""

LLVM_UNREALIGNED = """
0000000000000000 <f>:
       0:      \tpushq\t%rbp
       1:      \tsubq\t$0xd0, %rsp
       8:      \tleaq\t0x80(%rsp), %rbp
      23:      \tvmovaps\t%ymm3, 0xa0(%rsp)
      58:      \tvmovaps\t0x60(%rsp), %ymm0
      78:      \tretq
"""

# A pointer rounded inside the frame leaves %rsp as the caller left it, so the
# spill beside it is still unsafe.
ROUNDED_POINTER_AND_SPILL = POINTER_ROUNDED.replace(
    "  19:\tret", "  19:\tvmovaps %zmm1,0x40(%rsp)\n  1f:\tret"
)
LLVM_ROUNDED_POINTER_AND_SPILL = LLVM_POINTER_ROUNDED.replace(
    "      19:      \tretq", "      19:      \tvmovaps\t%zmm1, 0x40(%rsp)\n      1f:      \tretq"
)

# `n & ~31` on a loop bound masks a register that has nothing to do with the frame.
LOOP_BOUND_MASK = BROKEN.replace(" 533:", " 530:\tand    $0xffffffffffffffe0,%rdi\n 533:")
LLVM_LOOP_BOUND_MASK = LLVM_UNREALIGNED.replace(
    "      23:", "      1f:      \tandq\t$-0x20, %rdi\n      23:"
)

# A 16-byte mask gives no more than the ABI does.
LLVM_REALIGNED_16 = LLVM_REALIGNED_32.replace("$-0x20", "$-0x10")


# ssimulacra2_picture_to_linear_rgb_avx2 from gcc 16.2.0 (-O3 -DNDEBUG), cut to the
# instructions that carry the pointer: %rbp is reloaded with a pointer rounded up earlier.
RBP_ROUNDED_POINTER = """
0000000000003710 <ssimulacra2_picture_to_linear_rgb_avx2>:
    3718:\tpush   %rbp
    378a:\tlea    0x21f(%rsp),%rax
    3792:\tand    $0xffffffffffffffe0,%rax
    3b46:\tmov    %rax,0xd0(%rsp)
    3d2a:\tmov    0xd0(%rsp),%rbp
    3e1f:\tvmovss %xmm13,0x0(%rbp)
    40da:\tvmovaps 0x0(%rbp),%ymm4
    4aaa:\tpop    %rbp
    4aab:\tret
"""
RBP_ROUNDED_IN_PLACE = """
0000000000000000 <rounds_rbp>:
   0:\tlea    0x3f(%rsp),%rbp
   5:\tand    $0xffffffffffffffe0,%rbp
   9:\tvmovaps %ymm0,0x20(%rbp)
   e:\tret
"""
RBP_FRAME_BASE = """
0000000000000000 <frame_pointer>:
   0:\tpush   %rbp
   1:\tmov    %rsp,%rbp
   4:\tsub    $0x60,%rsp
   8:\tvmovaps %ymm6,-0x40(%rbp)
   d:\tvmovaps -0x40(%rbp),%ymm6
  12:\tret
"""
RBP_NEVER_LOADED = """
0000000000000000 <frame_pointer.cold>:
   0:\tvmovaps -0x40(%rbp),%ymm6
   5:\tret
"""
# The parent's frame base is used before the function loads %rbp with something else.
RBP_LOADED_LATER = RBP_NEVER_LOADED.replace("   5:", "   5:\tmov    0x20(%rsp),%rbp\n   a:")


def test_a_later_load_does_not_excuse_an_access_through_the_inherited_rbp() -> None:
    findings = gate.scan_disassembly(RBP_LOADED_LATER)
    assert [insn for _, insn in findings] == ["0:\tvmovaps -0x40(%rbp),%ymm6"]


def test_accepts_a_rounded_pointer_held_in_rbp() -> None:
    assert gate.scan_disassembly(RBP_ROUNDED_POINTER) == []
    assert gate.scan_disassembly(RBP_ROUNDED_IN_PLACE) == []


def test_an_rsp_spill_is_unsafe_beside_a_pointer_in_rbp() -> None:
    spill = "    4aa0:\tvmovaps %ymm7,0x110(%rsp)\n    4aaa:"
    findings = gate.scan_disassembly(RBP_ROUNDED_POINTER.replace("    4aaa:", spill))
    assert [insn for _, insn in findings] == ["4aa0:\tvmovaps %ymm7,0x110(%rsp)"]


def test_flags_wide_accesses_through_a_frame_base_in_rbp() -> None:
    """Every form that leaves %rbp at a fixed offset from %rsp, and an unknown %rbp."""
    sources = {"mov    %rsp,%rbp", "lea    0x80(%rsp),%rbp", "movq\t%rsp, %rbp"}
    for source in sources | {"leaq\t0x80(%rsp), %rbp"}:
        text = RBP_FRAME_BASE.replace("mov    %rsp,%rbp", source)
        assert len(gate.scan_disassembly(text)) == len(["store", "reload"]), source
    assert len(gate.scan_disassembly(RBP_NEVER_LOADED)) == 1
    weak = RBP_ROUNDED_IN_PLACE.replace("ffe0,%rbp", "fff0,%rbp")
    assert len(gate.scan_disassembly(weak)) == 1, "a 16-byte mask does not align 32 bytes"


def test_flags_unrealigned_zmm_spill() -> None:
    findings = gate.scan_disassembly(BROKEN)
    assert len(findings) == EXPECTED_BROKEN_FINDINGS, findings
    assert all(fn == "ssim_accumulate_avx512" for fn, _ in findings)
    # Both directions of the move are reported, store and reload.
    assert any("%zmm28,0x1a0(%rsp)" in insn for _, insn in findings)
    assert any("0x1a0(%rsp),%zmm28" in insn for _, insn in findings)


def test_accepts_frame_realignment() -> None:
    assert gate.scan_disassembly(REALIGNED) == []


def test_accepts_rounded_scratch_pointer() -> None:
    """gcc's other correct idiom: round a pointer inside an oversized frame."""
    assert gate.scan_disassembly(POINTER_ROUNDED) == []


def test_accepts_the_llvm_objdump_spelling_of_a_realigned_frame() -> None:
    """clang realigns its frame on Win64; llvm-objdump prints the mask as ``$-0x20``."""
    assert gate.scan_disassembly(LLVM_REALIGNED_32) == []
    assert gate.scan_disassembly(LLVM_REALIGNED_64) == []
    assert gate.scan_disassembly(LLVM_POINTER_ROUNDED) == []


def test_flags_a_clang_frame_without_realignment() -> None:
    findings = [insn for _, insn in gate.scan_disassembly(LLVM_UNREALIGNED)]
    assert len(findings) == len(["store", "reload"]), findings
    assert "%ymm3, 0xa0(%rsp)" in findings[0]
    assert "0x60(%rsp), %ymm0" in findings[1]


def test_a_16_byte_mask_does_not_excuse_a_wide_access() -> None:
    assert gate.scan_disassembly(LLVM_REALIGNED_16)


def test_a_mask_on_another_register_does_not_excuse_a_wide_spill() -> None:
    """Only a mask on %rsp aligns the frame; a loop bound or a rounded pointer does not."""
    for text, unsafe in (
        (LOOP_BOUND_MASK, EXPECTED_BROKEN_FINDINGS),
        (LLVM_LOOP_BOUND_MASK, 2),
        (ROUNDED_POINTER_AND_SPILL, 1),
        (LLVM_ROUNDED_POINTER_AND_SPILL, 1),
    ):
        assert len(gate.scan_disassembly(text)) == unsafe, text


def test_a_mask_excuses_accesses_up_to_its_own_width() -> None:
    """In both spellings: 32 bytes are enough for ymm only, 64 and more also for zmm."""
    for gnu, llvm in (("e0", "20"), ("c0", "40"), ("80", "80"), ("00", "100")):
        narrow = llvm == "20"
        zmm_gnu = REALIGNED.replace("c0,%rsp", f"{gnu},%rsp")
        zmm_llvm = LLVM_REALIGNED_64.replace("$-0x40", f"$-0x{llvm}")
        assert len(gate.scan_disassembly(zmm_gnu)) == (1 if narrow else 0), gnu
        assert len(gate.scan_disassembly(zmm_llvm)) == (2 if narrow else 0), llvm
        assert gate.scan_disassembly(zmm_gnu.replace("%zmm", "%ymm")) == [], gnu
        assert gate.scan_disassembly(zmm_llvm.replace("%zmm", "%ymm")) == [], llvm


def test_accepts_fixed_function() -> None:
    assert gate.scan_disassembly(FIXED) == []


def test_ignores_128_bit_saves() -> None:
    """16-byte alignment is exactly what the MS x64 ABI guarantees."""
    assert gate.scan_disassembly(XMM_ONLY) == []


def test_realignment_does_not_leak_into_the_next_function() -> None:
    """A realigned frame must not excuse the function that follows it."""
    findings = gate.scan_disassembly(REALIGNED + BROKEN)
    assert len(findings) == EXPECTED_BROKEN_FINDINGS, findings


def test_timing_summary_names_the_slowest_files_first() -> None:
    line = gate.timing_summary(
        [(Path("a.o"), 0.5), (Path("b.exe"), 12.0), (Path("c.o"), 3.0), (Path("d.o"), 0.1)],
        15.6,
    )
    assert line == "scan took 15.6 s; slowest: b.exe 12.0 s, c.o 3.0 s, a.o 0.5 s"


def test_timing_summary_with_fewer_files_than_the_top() -> None:
    assert gate.timing_summary([(Path("a.o"), 1.25)], 1.25) == "scan took 1.2 s; slowest: a.o 1.2 s"


def test_timing_summary_without_files() -> None:
    assert gate.timing_summary([], 0.0) == "scan took 0.0 s; slowest: none"
