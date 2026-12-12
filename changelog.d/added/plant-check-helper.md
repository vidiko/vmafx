- **Planted-case check helper** (`scripts/dev/plant_check.py`): runs the clean, plant and
  restore builds of a planted-defect check on a git work tree, restores with `git apply -R`,
  and fails when a restored object differs from the clean build or a planted object never
  changed, so a stale object can no longer pass for a broken fix
  ([guide](docs/development/plant-check.md)).
