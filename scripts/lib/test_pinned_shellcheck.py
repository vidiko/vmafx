# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Verify the ShellCheck pin and version output contract."""

from __future__ import annotations

from pathlib import Path

import pytest

from scripts.lib import pinned_shellcheck


def write_pin_config(tmp_path: Path, repo: str, rev: str) -> Path:
    """Write a one-entry pre-commit config."""
    config = tmp_path / ".pre-commit-config.yaml"
    config.write_text(f"repos:\n  - repo: {repo}\n    rev: {rev}\n", encoding="utf-8")
    return config


def test_pin_config(tmp_path: Path) -> None:
    """The package revision yields a three-component binary version."""
    config = write_pin_config(tmp_path, pinned_shellcheck.SHELLCHECK_REPO, "v0.11.0.1")
    assert pinned_shellcheck.read_pin(config) == ("0.11.0", "0.11.0.1")


def test_revision_requires_four_components(tmp_path: Path) -> None:
    """A binary version alone is not a valid shellcheck-py revision."""
    config = write_pin_config(tmp_path, pinned_shellcheck.SHELLCHECK_REPO, "v0.11.0")
    with pytest.raises(pinned_shellcheck.ShellCheckError, match="invalid rev"):
        pinned_shellcheck.read_pin(config)


def test_pin_requires_the_exact_repo(tmp_path: Path) -> None:
    """A different repo with a matching revision does not provide the pin."""
    config = write_pin_config(tmp_path, "https://example.invalid/shellcheck-py", "v0.11.0.1")
    with pytest.raises(pinned_shellcheck.ShellCheckError, match="missing repo"):
        pinned_shellcheck.read_pin(config)


def test_unparseable_version_output(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Malformed version output fails with the selected path and installation fix."""
    fake = tmp_path / "shellcheck"
    fake.write_text("#!/bin/sh\necho 'version: unknown'\n", encoding="utf-8")
    fake.chmod(0o700)
    monkeypatch.setenv("SHELLCHECK_BIN", str(fake))
    with pytest.raises(pinned_shellcheck.ShellCheckError, match="unparseable") as caught:
        pinned_shellcheck.resolve_shellcheck()
    message = str(caught.value)
    assert str(fake) in message
    assert "0.11.0" in message
    assert "pip install shellcheck-py==0.11.0.1" in message
