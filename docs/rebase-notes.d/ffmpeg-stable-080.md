## FFmpeg n9.1 and shared fix series v0.8.0 (2026-12-29)

The stable release adds Vulkan header compatibility and cleans up a
partially initialized execution pool. The FFmpeg base stays at
`74e4393595cf2b5857f0da925c4e0dd74ea306e5`. Refreshing the four local
patches after all 46 shared patches changes only the blob IDs and hunk
positions in patches 0003 and 0004.

Run `python3 scripts/ci/ffmpeg_patch_stack.py --check` to reproduce tree
`7a69b34243f2f77aed77c5339eb62765335e4229`. This checks source replay.
The release reports software-device tests for patches 0030 and 0046.
Hardware results for those changes are still outstanding.
