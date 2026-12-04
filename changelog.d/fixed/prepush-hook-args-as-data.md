- Lefthook's `pre-push` hook now hands the remote name and URL to the
  pre-commit framework as data. A remote whose name or URL contained shell
  syntax such as `;` or `&` previously ran that text as shell code, and the
  framework received a truncated URL. Checkouts whose Lefthook hook shims
  predate the `rc:` entry in `lefthook.yml` must run `lefthook install` once
  after pulling; otherwise the `pre-push` stage stops with a missing
  remote-argument error.
