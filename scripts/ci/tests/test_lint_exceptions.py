# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Positive, negative and boundary cases for lint_exceptions.py (HISS-15)."""

from __future__ import annotations

import contextlib
import datetime as dt
import importlib.util
import io
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock

import yaml  # type: ignore[import-untyped]  # no PyYAML stubs in the hook environment

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
from scripts.ci.tests import symlink_test_support as links  # noqa: E402

_SPEC = importlib.util.spec_from_file_location(
    "lint_exceptions", ROOT / "scripts/ci/lint_exceptions.py"
)
assert _SPEC is not None and _SPEC.loader is not None
le = importlib.util.module_from_spec(_SPEC)
sys.modules["lint_exceptions"] = le  # the dataclass needs its module registered
_SPEC.loader.exec_module(le)

TODAY = dt.date(2026, 10, 5)
ENTRY = """\
[[exception]]
path = "a/b.c"
reason = "mirror"
expires = {expires}
"""


class LintExceptionsTests(unittest.TestCase):
    """Parse, validate and apply the list against a throw-away root."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / le.LIST_DIR).mkdir(parents=True)

    def write(self, rule: str, text: str) -> None:
        (self.root / le.LIST_DIR / f"{rule}.toml").write_text(
            textwrap.dedent(text), encoding="utf-8"
        )

    def findings(self, tracked: set[str] | None = None) -> list[str]:
        entries, bad = le.load(self.root)
        found: list[str] = bad + le.validate(entries, frozenset(tracked or {"a/b.c"}), TODAY)
        return found

    def test_live_entry_is_clean_and_drops_its_file(self) -> None:
        self.write("spdx", ENTRY.format(expires="2026-12-31"))
        self.assertEqual(self.findings(), [])
        self.assertEqual(le.still_read("spdx", ["a/b.c", "x.c"], self.root, TODAY), ["x.c"])

    def test_exception_is_per_rule(self) -> None:
        self.write("spdx", ENTRY.format(expires="2026-12-31"))
        self.assertEqual(le.still_read("copyright", ["a/b.c"], self.root, TODAY), ["a/b.c"])

    def test_expired_entry_no_longer_holds_and_is_reported(self) -> None:
        self.write("spdx", ENTRY.format(expires="2026-10-04"))
        self.assertEqual(le.still_read("spdx", ["a/b.c"], self.root, TODAY), ["a/b.c"])
        self.assertIn("expired on 2026-10-04", "\n".join(self.findings()))

    def test_entry_expiring_today_still_holds(self) -> None:
        self.write("spdx", ENTRY.format(expires="2026-10-05"))
        self.assertEqual(le.still_read("spdx", ["a/b.c"], self.root, TODAY), [])
        self.assertEqual(self.findings(), [])

    def test_expiry_beyond_the_cap_is_refused(self) -> None:
        self.write("spdx", ENTRY.format(expires="2030-01-01"))
        self.assertIn("days out", "\n".join(self.findings()))

    def test_missing_field_is_refused(self) -> None:
        self.write("spdx", '[[exception]]\npath = "a/b.c"\nexpires = 2026-12-31\n')
        self.assertIn("needs path, reason, expires", "\n".join(self.findings()))

    def test_expiry_must_be_a_date(self) -> None:
        self.write("spdx", ENTRY.format(expires='"never"'))
        self.assertIn("expires a TOML date", "\n".join(self.findings()))

    def test_pattern_and_untracked_paths_are_refused(self) -> None:
        self.write("spdx", ENTRY.format(expires="2026-12-31").replace("a/b.c", "a/*.c"))
        self.assertIn("not a pattern", "\n".join(self.findings({"a/x.c"})))
        self.write("spdx", ENTRY.format(expires="2026-12-31"))
        self.assertIn("not a tracked file", "\n".join(self.findings({"other.c"})))

    def test_rule_must_match_the_file_name(self) -> None:
        self.write("spdx", ENTRY.format(expires="2026-12-31") + 'rule = "copyright"\n')
        self.assertIn("differs from the file name", "\n".join(self.findings()))

    def test_duplicate_is_refused(self) -> None:
        self.write("spdx", ENTRY.format(expires="2026-12-31") * 2)
        self.assertIn("declared twice", "\n".join(self.findings()))

    def test_two_jobs_of_one_workflow_are_two_entries(self) -> None:
        one = ENTRY.format(expires="2026-12-31")
        self.write("hosted-runner-label", one + 'job = "a"\n' + one + 'job = "b"\n')
        self.assertEqual(self.findings(), [])

    def test_one_job_declared_twice_is_refused(self) -> None:
        one = ENTRY.format(expires="2026-12-31") + 'job = "a"\n'
        self.write("hosted-runner-label", one * 2)
        self.assertIn("hosted-runner-label: a/b.c (a): declared twice", self.findings())

    def test_entries_without_the_part_key_are_one_entry_per_file(self) -> None:
        self.write("hosted-runner-label", ENTRY.format(expires="2026-12-31") * 2)
        self.assertIn("hosted-runner-label: a/b.c: declared twice", self.findings())

    def test_part_key_belongs_to_its_rule_only(self) -> None:
        one = ENTRY.format(expires="2026-12-31")
        self.write("spdx", one + 'job = "a"\n' + one + 'job = "b"\n')
        self.assertIn("spdx: a/b.c: declared twice", self.findings())

    def test_unparseable_file_is_refused(self) -> None:
        self.write("spdx", "[[exception\n")
        self.assertIn("unreadable", "\n".join(self.findings()))

    def test_absolute_path_argument_resolves_under_the_root(self) -> None:
        self.write("spdx", ENTRY.format(expires="2026-12-31"))
        absolute = str(self.root.resolve() / "a/b.c")
        self.assertEqual(le.still_read("spdx", [absolute], self.root.resolve(), TODAY), [])

    def test_no_files_gives_no_output(self) -> None:
        self.assertEqual(le.still_read("spdx", [], self.root, TODAY), [])


def declared_rows() -> list[dict[str, object]]:
    """The entries of the repository's own exceptions.yaml; none once the last one is removed."""
    target = ROOT / le.ROOT_FILE
    if not target.is_file():
        return []
    rows: list[dict[str, object]] = yaml.safe_load(target.read_text(encoding="utf-8"))["exceptions"]
    return rows


class RootExceptionsTests(unittest.TestCase):
    """Validate the root exceptions.yaml against a throw-away root."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def found(self, now: dt.date = TODAY, /, **change: object) -> list[str]:
        row: dict[str, object] = {
            "rule": "CITestsID",
            "category": "D",
            "entered": "2026-10-05",
            "expires": "2027-02-02",
            "reason": "stated",
        }
        row.update(change)
        kept = {key: value for key, value in row.items() if value is not None}
        return self.found_doc({"exceptions": [kept]}, now)

    def found_doc(self, doc: object, now: dt.date = TODAY) -> list[str]:
        (self.root / le.ROOT_FILE).write_text(yaml.safe_dump(doc), encoding="utf-8")
        found: list[str] = le.root_findings(self.root, now)
        return found

    def test_a_directory_is_refused(self) -> None:
        (self.root / le.ROOT_FILE).mkdir()
        self.assertIn("not a regular file", le.root_findings(self.root, TODAY)[0])

    def test_a_dangling_link_is_refused(self) -> None:
        links.skip_without_symlinks(self.root)
        target = self.root / le.ROOT_FILE
        target.symlink_to(self.root / "absent")
        self.assertIn("not a regular file", le.root_findings(self.root, TODAY)[0])

    def test_wrong_values_for_explicit_tags_are_refused(self) -> None:
        for value in ("!!bool abc", "!!timestamp abc"):
            with self.subTest(value=value):
                text = f"exceptions:\n  - reason: {value}\n"
                (self.root / le.ROOT_FILE).write_text(text, encoding="utf-8")
                self.assertIn("unreadable", le.root_findings(self.root, TODAY)[0])

    def test_merge_keys_are_refused(self) -> None:
        text = 'exceptions:\n  - <<: {expires: "2027-01-01"}\n    expires: "2027-02-02"\n'
        (self.root / le.ROOT_FILE).write_text(text, encoding="utf-8")
        self.assertIn("merged key '<<'", le.root_findings(self.root, TODAY)[0])

    def test_absent_file_has_no_findings(self) -> None:
        self.assertEqual(le.root_findings(self.root, TODAY), [])

    def test_full_category_interval_is_clean_as_text_or_date(self) -> None:
        self.assertEqual(self.found(), [])
        self.assertEqual(self.found(expires=dt.date(2027, 2, 2)), [])

    def test_entry_holds_on_its_last_day_and_fails_the_day_after(self) -> None:
        last = dt.date(2027, 2, 2)
        self.assertEqual(self.found(last), [])
        self.assertEqual(
            self.found(last + dt.timedelta(days=1)),
            ["exceptions.yaml CITestsID: expired on 2027-02-02"],
        )

    def test_interval_is_bound_by_the_category(self) -> None:
        cases = {"B": ("2026-10-08", "2026-10-09"), "C": ("2026-10-15", "2026-10-16")}
        cases["D"] = ("2027-02-02", "2027-02-03")
        for category, (good, bad) in cases.items():
            with self.subTest(category=category):
                self.assertEqual(self.found(category=category, expires=good), [])
                self.assertIn("days from entered", self.found(category=category, expires=bad)[0])

    def test_missing_empty_or_malformed_field_is_named(self) -> None:
        for key in le.ROOT_REQUIRED:
            for value in (None, "", 7):
                with self.subTest(key=key, value=value):
                    self.assertIn("needs rule, category", self.found(**{key: value})[0])

    def test_unknown_category_key_and_future_entry_are_refused(self) -> None:
        self.assertIn("is not one of", self.found(category="E")[0])
        self.assertIn("unknown key", self.found(path="a/b.c")[0])
        self.assertIn("in the future", self.found(dt.date(2026, 10, 4))[0])

    def test_duplicate_rule_is_refused(self) -> None:
        self.found()
        row = yaml.safe_load((self.root / le.ROOT_FILE).read_text())["exceptions"][0]
        self.assertEqual(
            self.found_doc({"exceptions": [row, row]}),
            ["exceptions.yaml CITestsID: declared twice"],
        )

    def test_wrong_document_shape_is_refused(self) -> None:
        docs: tuple[object, ...] = ([], {}, {"exceptions": {}}, {"exceptions": [], "other": 1})
        for doc in docs:
            with self.subTest(doc=doc):
                self.assertIn("needs one key", self.found_doc(doc)[0])
        self.assertIn("needs rule", self.found_doc({"exceptions": ["CITestsID"]})[0])
        (self.root / le.ROOT_FILE).write_text("exceptions: [", encoding="utf-8")
        self.assertIn("unreadable", le.root_findings(self.root, TODAY)[0])

    def test_module_loads_and_filters_without_pyyaml(self) -> None:
        spec = importlib.util.spec_from_file_location(
            "le_bare", ROOT / "scripts/ci/lint_exceptions.py"
        )
        assert spec is not None and spec.loader is not None
        bare = importlib.util.module_from_spec(spec)
        with mock.patch.dict(sys.modules, {"yaml": None, "le_bare": bare}):
            spec.loader.exec_module(bare)
            with contextlib.redirect_stdout(io.StringIO()) as out:
                code = bare.main(["lint_exceptions.py", "filter", "spdx", "--", "README.md"])
        self.assertEqual((code, out.getvalue()), (0, "README.md\n"))

    def test_filter_output_uses_lf_on_every_platform(self) -> None:
        result = subprocess.run(  # noqa: S603 -- fixed interpreter and script argv
            [
                sys.executable,
                str(ROOT / "scripts/ci/lint_exceptions.py"),
                "filter",
                "spdx",
                "--",
                "README.md",
            ],
            capture_output=True,
            check=False,
            timeout=60,
        )
        self.assertEqual((result.returncode, result.stdout), (0, b"README.md\n"), result.stderr)

    def test_repeated_keys_and_deep_nesting_are_refused(self) -> None:
        entry = "exceptions:\n  - rule: A\n    expires: 2026-01-01\n    expires: 2027-01-01\n"
        cases = {
            entry: "repeated or merged key 'expires'",
            "exceptions: [1]\nexceptions: []\n": "repeated or merged key 'exceptions'",
            "exceptions: " + "[" * 20000: "unreadable",
        }
        for text, wanted in cases.items():
            with self.subTest(wanted=wanted):
                (self.root / le.ROOT_FILE).write_text(text, encoding="utf-8")
                self.assertIn(wanted, le.root_findings(self.root, TODAY)[0])

    def test_rule_name_is_compared_without_outer_spaces(self) -> None:
        self.found()
        row = yaml.safe_load((self.root / le.ROOT_FILE).read_text())["exceptions"][0]
        twin = {**row, "rule": "CITestsID "}
        self.assertEqual(
            self.found_doc({"exceptions": [row, twin]}),
            ["exceptions.yaml CITestsID: declared twice"],
        )

    def test_the_check_command_reports_an_expired_root_entry(self) -> None:
        rows = declared_rows()
        if not rows:
            self.skipTest("the repository declares no root exception")
        last = max(dt.date.fromisoformat(str(row["expires"])) for row in rows)
        late = (last + dt.timedelta(days=1)).isoformat()
        with (
            mock.patch.dict(os.environ, {"LINT_EXCEPTIONS_TODAY": late}),
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()) as err,
        ):
            code = le.main(["lint_exceptions.py", "check"])
        self.assertEqual(code, 1)
        for row in rows:
            self.assertIn(f"exceptions.yaml {row['rule']}: expired on", err.getvalue())

    def test_every_entry_of_this_repository_expires(self) -> None:
        rows = declared_rows()
        if not rows:
            self.skipTest("the repository declares no root exception")
        after = max(dt.date.fromisoformat(str(row["expires"])) for row in rows)
        late = le.root_findings(ROOT, after + dt.timedelta(days=1))
        self.assertEqual(len(late), len(rows))


class OsvScannerTests(unittest.TestCase):
    """Validate root osv-scanner.toml against a throw-away root."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def write_osv(self, text: str) -> None:
        (self.root / le.OSV_FILE).write_text(textwrap.dedent(text), encoding="utf-8")

    def test_absent_file_gives_no_findings(self) -> None:
        self.assertEqual(le.osv_findings(self.root, TODAY), [])

    def test_live_entry_is_clean(self) -> None:
        self.write_osv("""\
            [[IgnoredVulns]]
            id = "GO-2026-5932"
            reason = "unreachable"
            ignoreUntil = 2026-12-31
        """)
        self.assertEqual(le.osv_findings(self.root, TODAY), [])

    def test_expired_entry_is_reported(self) -> None:
        yesterday = TODAY - dt.timedelta(days=1)
        self.write_osv(f"""\
            [[IgnoredVulns]]
            id = "GO-2026-5932"
            reason = "unreachable"
            ignoreUntil = {yesterday}
        """)
        findings = le.osv_findings(self.root, TODAY)
        self.assertEqual(len(findings), 1)
        self.assertIn(f"osv-scanner.toml GO-2026-5932: expired on {yesterday}", findings[0])

    def test_boundary_today_is_clean(self) -> None:
        self.write_osv(f"""\
            [[IgnoredVulns]]
            id = "GO-2026-5932"
            reason = "unreachable"
            ignoreUntil = {TODAY}
        """)
        self.assertEqual(le.osv_findings(self.root, TODAY), [])

    def test_missing_ignore_until_gives_needs_finding(self) -> None:
        self.write_osv("""\
            [[IgnoredVulns]]
            id = "GO-2026-5932"
            reason = "unreachable"
        """)
        findings = le.osv_findings(self.root, TODAY)
        self.assertEqual(len(findings), 1)
        self.assertIn("needs id, reason, ignoreUntil (a TOML date)", findings[0])

    def test_quoted_string_date_gives_needs_finding(self) -> None:
        self.write_osv("""\
            [[IgnoredVulns]]
            id = "GO-2026-5932"
            reason = "unreachable"
            ignoreUntil = "2026-12-31"
        """)
        findings = le.osv_findings(self.root, TODAY)
        self.assertEqual(len(findings), 1)
        self.assertIn("needs id, reason, ignoreUntil (a TOML date)", findings[0])

    def test_duplicate_id_is_refused(self) -> None:
        self.write_osv("""\
            [[IgnoredVulns]]
            id = "GO-2026-5932"
            reason = "unreachable"
            ignoreUntil = 2026-12-31

            [[IgnoredVulns]]
            id = "GO-2026-5932"
            reason = "duplicate"
            ignoreUntil = 2026-12-31
        """)
        findings = le.osv_findings(self.root, TODAY)
        self.assertIn("osv-scanner.toml GO-2026-5932: declared twice", findings)

    def test_expiry_beyond_cap_is_refused(self) -> None:
        self.write_osv("""\
            [[IgnoredVulns]]
            id = "GO-2026-5932"
            reason = "unreachable"
            ignoreUntil = 2030-01-01
        """)
        findings = le.osv_findings(self.root, TODAY)
        self.assertEqual(len(findings), 1)
        self.assertIn("more than 400 days out", findings[0])


class RepositoryListTests(unittest.TestCase):
    """The tracked list passes, and a stale or expired entry fails the CLI."""

    def run_cli(self, *args: str, today: str | None = None) -> subprocess.CompletedProcess[str]:
        env = {"PATH": "/usr/bin:/bin:/usr/local/bin"}
        # A native Windows git is not under those POSIX prefixes; append the
        # resolved git directory so the subprocess can resolve it (HISS-21).
        git_dir = shutil.which("git")
        if git_dir:
            env["PATH"] += os.pathsep + str(Path(git_dir).parent)

        if today:
            env["LINT_EXCEPTIONS_TODAY"] = today
        return subprocess.run(  # noqa: S603 -- fixed interpreter and script argv
            [sys.executable, str(ROOT / "scripts/ci/lint_exceptions.py"), *args],
            capture_output=True,
            text=True,
            check=False,
            env=env,
            cwd=ROOT,
            timeout=120,
        )

    def test_tracked_list_passes(self) -> None:
        res = self.run_cli("check")
        self.assertEqual(res.returncode, 0, res.stderr)

    def test_the_cli_fails_once_the_entries_expire(self) -> None:
        res = self.run_cli("check", today="2099-01-01")
        self.assertEqual(res.returncode, 1)
        self.assertIn("expired on", res.stderr)

    def test_host_c_list_names_every_pelorus_mirror_file(self) -> None:
        mirror = [
            line
            for line in (ROOT / "scripts/ci/pelorus-mirror-paths.txt").read_text().splitlines()
            if line and not line.startswith("#")
        ]
        self.assertEqual(len(mirror), 10)
        entries, bad = le.load(ROOT)
        self.assertEqual(bad, [])
        listed = {e.path for e in entries if e.rule == "host-c-cpp"}
        self.assertTrue(set(mirror) <= listed)
        planted = "core/src/interop/planted_unlisted.c"
        self.assertEqual(le.still_read("host-c-cpp", [*mirror, planted]), [planted])

    def test_unknown_command_is_a_usage_error(self) -> None:
        self.assertEqual(self.run_cli("bogus").returncode, 2)


if __name__ == "__main__":
    unittest.main()
