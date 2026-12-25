- **CI** The Windows pre-commit job no longer fails on the size of a workflow
  file. Windows line endings pushed `docker-publish-operator-node.yml` over the
  audit's default limit, so
  [the limit is declared](docs/development/praetor-gate.md) and a test checks
  every workflow against it.
