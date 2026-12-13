- Reviewed Renovate updates now carry `hold`. The catch-all rule omits the label
  so automerged updates can land. Regression tests detect missing reviewed rules,
  missing or misplaced holds, holds that can reach automerged updates,
  unsupported selectors on review or automerge rules, and `overrideDatasource`,
  `overrideDepName`, or `overridePackageName` overrides on any package rule.
  The merge train guard now refuses pull requests that carry `hold`.
