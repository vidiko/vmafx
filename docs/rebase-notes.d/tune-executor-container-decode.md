## Tune executor container decode (2026-11-30)

`pkg/tune/executor` decodes a container reference once per `RunPlan` and each encoded container in its score workdir before `RunScore`, through `scorecli.NeedsDecode` / `scorecli.DecodeCommand` and the injectable `DecodeRunner`. A rebase keeps the reference decode outside the per-cell score workdir and the decode-failure path before vmaf. No upstream Netflix file is touched.
