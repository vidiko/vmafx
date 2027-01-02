#!/usr/bin/env python3
# Copyright 2026 luoye-cpu
# SPDX-License-Identifier: EUPL-1.2
"""COSIGN_VERSION is the only owner of every cosign-installer input."""

from __future__ import annotations

import importlib.util
import json
import re
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
SPEC = importlib.util.spec_from_file_location(
    "workflow_versions_cosign", ROOT / "scripts/ci/check-workflow-versions.py"
)
assert SPEC is not None and SPEC.loader is not None
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)

CHECK = MODULE.check_cosign_pins
WANT = "3.1.4"
COSIGN_ANY_RE = re.compile(r"cosign-release:")


class CosignVersionSingleSource(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.workflows = self.root / ".github/workflows"
        self.workflows.mkdir(parents=True)

    def write(self, text: str, name: str = "sign.yml") -> Path:
        path = self.workflows / name
        path.write_text(text, encoding="utf-8")
        return path

    def fixture(self, env: str = '  COSIGN_VERSION: "3.1.4"\n', release: str = "") -> str:
        return (
            "name: sign\n"
            "env:\n"
            f"{env}"
            "jobs:\n"
            "  sign:\n"
            "    steps:\n"
            "      - uses: sigstore/cosign-installer\n"
            "        with:\n"
            f"          cosign-release: {release or 'v${{ env.COSIGN_VERSION }}'}\n"
        )

    def test_repository_uses_derived_inputs(self) -> None:
        want = MODULE.load_config(ROOT).get("COSIGN_VERSION")
        self.assertEqual(CHECK(ROOT, want), [])
        count = sum(
            len(COSIGN_ANY_RE.findall(path.read_text(encoding="utf-8")))
            for path in sorted((ROOT / ".github/workflows").glob("*.y*ml"))
        )
        self.assertEqual(count, 23)

    def test_literal_input_fails(self) -> None:
        self.write(self.fixture(release='"v3.1.4"'))
        self.assertIn(
            "1 cosign-installer step(s) do not set cosign-release from env.COSIGN_VERSION",
            "\n".join(CHECK(self.root, WANT)),
        )

    def test_missing_env_fails(self) -> None:
        self.write(self.fixture(env=""))
        self.assertIn(
            "sign.yml must declare COSIGN_VERSION exactly once",
            "\n".join(CHECK(self.root, WANT)),
        )

    def test_duplicate_env_fails(self) -> None:
        self.write(self.fixture(env='  COSIGN_VERSION: "3.1.4"\n  COSIGN_VERSION: "3.1.4"\n'))
        self.assertIn(
            "sign.yml must declare COSIGN_VERSION exactly once",
            "\n".join(CHECK(self.root, WANT)),
        )

    def test_drifted_env_fails(self) -> None:
        self.write(self.fixture(env='  COSIGN_VERSION: "3.0.0"\n'))
        self.assertIn("pins COSIGN_VERSION '3.0.0'", "\n".join(CHECK(self.root, WANT)))

    def test_job_env_does_not_satisfy_the_mirror(self) -> None:
        self.write(
            "name: sign\n"
            "jobs:\n"
            "  sign:\n"
            "    env:\n"
            '      COSIGN_VERSION: "3.1.4"\n'
            "    steps:\n"
            "      - uses: sigstore/cosign-installer\n"
            "        with:\n"
            "          cosign-release: v${{ env.COSIGN_VERSION }}\n"
        )
        self.assertIn(
            "sign.yml must declare COSIGN_VERSION exactly once",
            "\n".join(CHECK(self.root, WANT)),
        )

    def test_a_github_env_write_shadows_the_mirror(self) -> None:
        self.write(
            self.fixture().replace(
                "    steps:\n",
                '    steps:\n      - run: echo "COSIGN_VERSION=2.0.0" >> "$GITHUB_ENV"\n',
            )
        )
        self.assertIn(
            "COSIGN_VERSION is set below the top level",
            "\n".join(CHECK(self.root, WANT)),
        )

    def test_suffix_after_the_expression_fails(self) -> None:
        self.write(self.fixture(release="v${{ env.COSIGN_VERSION }}-rc1"))
        self.assertIn(
            "1 cosign-installer step(s) do not set cosign-release from env.COSIGN_VERSION",
            "\n".join(CHECK(self.root, WANT)),
        )

    def test_installer_step_without_the_input_fails(self) -> None:
        self.write(
            "name: sign\n"
            "env:\n"
            '  COSIGN_VERSION: "3.1.4"\n'
            "jobs:\n"
            "  sign:\n"
            "    steps:\n"
            "      - uses: sigstore/cosign-installer\n"
        )
        self.assertIn(
            "1 cosign-installer step(s) do not set cosign-release from env.COSIGN_VERSION",
            "\n".join(CHECK(self.root, WANT)),
        )

    def test_a_commented_derived_input_does_not_offset_a_literal(self) -> None:
        self.write(
            "name: sign\n"
            "env:\n"
            '  COSIGN_VERSION: "3.1.4"\n'
            "jobs:\n"
            "  sign:\n"
            "    steps:\n"
            "      - uses: sigstore/cosign-installer\n"
            "        with:\n"
            '          cosign-release: "v3.1.4"\n'
            '          # cosign-release: "v${{ env.COSIGN_VERSION }}"\n'
        )
        self.assertIn(
            "1 cosign-installer step(s) do not set cosign-release from env.COSIGN_VERSION",
            "\n".join(CHECK(self.root, WANT)),
        )

    def test_a_trailing_comment_does_not_turn_a_literal_into_the_expression(self) -> None:
        self.write(self.fixture(release='"v3.1.4" # cosign-release: v${{ env.COSIGN_VERSION }}'))
        self.assertIn(
            "1 cosign-installer step(s) do not set cosign-release from env.COSIGN_VERSION",
            "\n".join(CHECK(self.root, WANT)),
        )

    def test_flow_style_job_env_override_is_seen(self) -> None:
        self.write(
            "name: sign\n"
            "env:\n"
            '  COSIGN_VERSION: "3.1.4"\n'
            "jobs:\n"
            "  sign:\n"
            '    env: {COSIGN_VERSION: "2.0.0"}\n'
            "    steps:\n"
            "      - uses: sigstore/cosign-installer\n"
            "        with:\n"
            "          cosign-release: v${{ env.COSIGN_VERSION }}\n"
        )
        self.assertIn(
            "COSIGN_VERSION is set below the top level",
            "\n".join(CHECK(self.root, WANT)),
        )

    def test_quoted_step_env_override_is_seen(self) -> None:
        self.write(
            "name: sign\n"
            "env:\n"
            '  COSIGN_VERSION: "3.1.4"\n'
            "jobs:\n"
            "  sign:\n"
            "    steps:\n"
            "      - uses: sigstore/cosign-installer\n"
            "        env:\n"
            '          "COSIGN_VERSION": "2.0.0"\n'
            "        with:\n"
            "          cosign-release: v${{ env.COSIGN_VERSION }}\n"
        )
        self.assertIn(
            "COSIGN_VERSION is set below the top level",
            "\n".join(CHECK(self.root, WANT)),
        )

    def test_a_job_level_override_shadows_the_mirror(self) -> None:
        self.write(
            "name: sign\n"
            "env:\n"
            '  COSIGN_VERSION: "3.1.4"\n'
            "jobs:\n"
            "  sign:\n"
            "    env:\n"
            '      COSIGN_VERSION: "2.0.0"\n'
            "    steps:\n"
            "      - uses: sigstore/cosign-installer\n"
            "        with:\n"
            "          cosign-release: v${{ env.COSIGN_VERSION }}\n"
        )
        self.assertIn(
            "COSIGN_VERSION is set below the top level",
            "\n".join(CHECK(self.root, WANT)),
        )

    def test_mixed_case_installer_step_is_counted(self) -> None:
        self.write(
            self.fixture(release='"v3.1.4"').replace(
                "uses: sigstore/cosign-installer", "uses: Sigstore/Cosign-Installer@v4"
            )
        )
        self.assertIn(
            "1 cosign-installer step(s) do not set cosign-release from env.COSIGN_VERSION",
            "\n".join(CHECK(self.root, WANT)),
        )

    def test_a_yaml_extension_workflow_is_checked(self) -> None:
        self.write(self.fixture(release='"v2.0.0"'), name="sign.yaml")
        self.assertIn(
            ".github/workflows/sign.yaml: 1 cosign-installer step(s)",
            "\n".join(CHECK(self.root, WANT)),
        )

    def test_a_github_env_write_is_seen_in_both_forms(self) -> None:
        installer = "      - uses: sigstore/cosign-installer\n"
        writes = {
            "name=value": 'echo "COSIGN_VERSION=2.0.0" >> "$GITHUB_ENV"',
            "delimiter": 'echo "COSIGN_VERSION<<EOF" >> "$GITHUB_ENV"',
        }
        for form, command in writes.items():
            with self.subTest(form=form):
                step = f"      - run: |\n          {command}\n"
                self.write(self.fixture().replace(installer, step + installer))
                self.assertIn(
                    "COSIGN_VERSION is set below the top level",
                    "\n".join(CHECK(self.root, WANT)),
                )

    def test_reading_the_mirror_in_a_run_step_is_no_override(self) -> None:
        installer = "      - uses: sigstore/cosign-installer\n"
        step = '      - run: |\n          echo "TAG=v$COSIGN_VERSION" >> "$GITHUB_ENV"\n'
        self.write(self.fixture().replace(installer, step + installer))
        self.assertEqual(CHECK(self.root, WANT), [])

    def test_renovate_manager_owns_config_and_workflows(self) -> None:
        data = json.loads((ROOT / "renovate.json").read_text(encoding="utf-8"))
        managers = [
            item
            for item in data["customManagers"]
            if item.get("depNameTemplate") == "sigstore/cosign"
        ]
        self.assertEqual(len(managers), 1)
        manager = managers[0]
        self.assertEqual(manager["datasourceTemplate"], "github-releases")
        patterns = " ".join(manager["managerFilePatterns"])
        self.assertIn("build-config", patterns)
        self.assertIn(".github/workflows", patterns)
        self.assertTrue(all("COSIGN_VERSION" in item for item in manager["matchStrings"]))
        want = MODULE.load_config(ROOT)["COSIGN_VERSION"]
        mirrors = [
            path
            for path in sorted((ROOT / ".github/workflows").glob("*.y*ml"))
            if "COSIGN_VERSION:" in path.read_text(encoding="utf-8")
        ]
        self.assertTrue(mirrors)
        # Each file on its own: joined text would hide a pattern that is gone.
        for path in [ROOT / "build-config.env", *mirrors]:
            with self.subTest(path=path.name):
                text = path.read_text(encoding="utf-8")
                self.assertEqual(self.renovate_values(manager["matchStrings"], text), [want])

    @staticmethod
    def renovate_values(patterns: list[str], text: str) -> list[str]:
        """Return every currentValue the manager's patterns extract from one file."""
        values: list[str] = []
        for pattern in patterns:
            # Renovate's RE2 syntax names groups as (?<name>).
            compiled = re.compile(pattern.replace("(?<", "(?P<"))
            values.extend(match["currentValue"] for match in compiled.finditer(text))
        return values


if __name__ == "__main__":
    unittest.main()
