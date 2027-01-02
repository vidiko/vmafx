<!-- markdownlint-disable MD013 MD046 MD060 -->
# Recipe — Score with a frame offset

**Situation:** the distorted stream starts a few frames late (or early) — a
truncated encoder warm-up, a missing first GOP. Scoring straight away pairs
every frame with the wrong reference and the number drops for no reason.

## The flags

`--frame_skip_ref N` skips the first N reference frames, and
`--frame_skip_dist N` the first N distorted frames; `--frame_cnt N` caps how
many frames are scored after the skip. When the distorted stream starts N
frames late (its frame 0 equals reference frame N), skip the reference's
leading frames with `--frame_skip_ref N`. When the distorted stream has N
extra leading frames (the reference starts late), use `--frame_skip_dist N`.
Cap both inputs at the common length.

## Measure the offset first

Score with no skip, then with candidate skips, and watch for the peak:

<!-- run-check:offset-zero exec=cli -->
```bash
vmaf -r testdata/ref_576x324_48f.yuv -d testdata/dis_576x324_48f.yuv \
    -w 576 -h 324 -p 420 -b 8 -m version=vmaf_v0.6.1 --backend cpu \
    --frame_cnt 40 --json -o offset0.json
```

<!-- run-check:offset-four exec=cli -->
```bash
vmaf -r testdata/ref_576x324_48f.yuv -d testdata/dis_576x324_48f.yuv \
    -w 576 -h 324 -p 420 -b 8 -m version=vmaf_v0.6.1 --backend cpu \
    --frame_skip_dist 4 --frame_cnt 40 --json -o offset4.json
```

## Reading it

```bash
python3 -c "import json; \
print('skip 0:', json.load(open('offset0.json'))['pooled_metrics']['vmaf']['mean']); \
print('skip 4:', json.load(open('offset4.json'))['pooled_metrics']['vmaf']['mean'])"
```

- The read-back block is illustrative; the two scoring blocks above are the
  commands held by the docs checker.
- On this aligned fixture pair, `offset-zero` reports mean **94.476188** and
  min **93.129024**, while skipping four distorted frames reports mean
  **89.597908** and min **84.807469**. `--frame_skip_dist` skips distorted
  frames only, so `offset-four` pairs reference frame *i* with distorted frame
  *i+4* and demonstrates the cost of a wrong skip.
- On a real late stream, `--frame_skip_ref` at the true offset produces the
  highest score; `--frame_skip_dist` on that same stream moves the pairing
  further out of phase. Skipping past the true offset misaligns in the other
  direction and the score falls again. Look for that peak, not a plateau.
- In FFmpeg, alignment is timestamps, not frame counts: `setpts=PTS-STARTPTS`
  and `trim` do this job inside a filter graph
  ([frame alignment](../reference/glossary.md#frame-alignment),
  [score exactly N frames](../usage/ffmpeg.md#score-exactly-n-frames)).

See the [glossary](../reference/glossary.md) — terms used here:
[frame alignment](../reference/glossary.md#frame-alignment).
