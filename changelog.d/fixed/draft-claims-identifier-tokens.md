- **Draft claim check:** `scripts/ci/draft_claims.py` no longer reads digits joined to an
  identifier by an underscore in a draft (such as `cos_1deg_sq` or `sm_75`) as numeric
  claims; evidence files still split at underscores, so a file name such as
  `src01_hrc00_576x324.yuv` still supplies `576x324`.
