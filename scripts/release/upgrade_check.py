#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Compare a previous release with a candidate production image.

The check downloads and verifies the previous release, scores a tracked raw
YUV fixture with the previous client and candidate CLI, verifies the previous
model with the candidate CLI, and checks the previous client against the
candidate library.  Every result is reported, including setup failures.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import platform
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Callable, cast

DEFAULT_OWNER = "vidiko/vmafx"
DEFAULT_TIMEOUT = 600
EXPECTED_MODEL = "vmaf_v0.6.1.json"
FIXTURE_NAME = "ref_576x324_48f.yuv"
FIXTURE_WIDTH = 576
FIXTURE_HEIGHT = 324
FIXTURE_PIXFMT = "420"
FIXTURE_BITDEPTH = 8
FIXTURE_CONTAINER_PATH = "/mnt/vmafx-fixture.yuv"
IMAGE_DIGEST = re.compile(r"^[^@\s]+@sha256:[0-9a-f]{64}$")
CHECKSUM_LINE = re.compile(r"^([0-9a-fA-F]{64})\s+[*]?([^\s]+)$")


class CheckError(Exception):
    """A setup or check failure suitable for a one-line report."""


def default_fixture() -> Path:
    """Return the small, tracked fixture used by both release checks."""
    return Path(__file__).resolve().parents[2] / "testdata" / FIXTURE_NAME


def resolve_fixture(fixture: Path | None) -> Path:
    """Require a regular, non-empty fixture file before starting containers."""
    path = (fixture or default_fixture()).resolve()
    if not path.is_file() or path.stat().st_size == 0:
        raise CheckError(f"fixture is missing or empty: {path}")
    return path


def validate_image_reference(image: str) -> str:
    """Require an immutable sha256-qualified image reference."""
    if not IMAGE_DIGEST.fullmatch(image):
        raise CheckError(f"image must be digest-qualified (name@sha256:...): {image!r}")
    return image


def fetch_url(url: str) -> bytes:
    """GET ``url`` and return the body; tests replace this wrapper."""
    try:
        with urllib.request.urlopen(url, timeout=DEFAULT_TIMEOUT) as resp:  # noqa: S310
            return cast(bytes, resp.read())
    except urllib.error.URLError as exc:
        raise CheckError(f"download failed for {url}: {exc}") from exc


def docker_run(
    image: str,
    *args: str,
    timeout: int = DEFAULT_TIMEOUT,
    docker_flags: list[str] | None = None,
) -> str:
    """Run a command in an immutable image and return stdout."""
    validate_image_reference(image)
    try:
        proc = subprocess.run(  # noqa: S603
            ["docker", "run", "--rm", *(docker_flags or []), image, *args],  # noqa: S607
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise CheckError(f"docker run failed: {exc}") from exc
    if proc.returncode != 0:
        command = args[0] if args else image
        raise CheckError(f"docker {command} exited {proc.returncode}: {proc.stderr[-400:]}")
    return proc.stdout


def _safe_asset_name(name: object) -> str:
    """Accept only a plain release filename, never a path."""
    if not isinstance(name, str) or not name:
        raise CheckError(f"release asset has invalid name: {name!r}")
    parts = name.replace("\\", "/").split("/")
    if len(parts) != 1 or parts[0] in {".", ".."}:
        raise CheckError(f"release asset name is not a basename: {name!r}")
    return name


def _release_assets(release: object) -> dict[str, tuple[str, str | None]]:
    """Validate release metadata and return each asset URL and API digest."""
    if not isinstance(release, dict) or not isinstance(release.get("assets"), list):
        raise CheckError("release metadata has no asset list")
    assets: dict[str, tuple[str, str | None]] = {}
    for raw in release["assets"]:
        if not isinstance(raw, dict):
            raise CheckError("release metadata contains a malformed asset")
        name = _safe_asset_name(raw.get("name"))
        url = raw.get("browser_download_url")
        if not isinstance(url, str) or not url:
            raise CheckError(f"release asset {name} has no download URL")
        digest = raw.get("digest")
        if digest is not None:
            if not isinstance(digest, str) or not re.fullmatch(r"sha256:[0-9a-fA-F]{64}", digest):
                raise CheckError(f"release asset {name} has an invalid SHA-256 digest")
            digest = digest.removeprefix("sha256:").lower()
        if name in assets:
            raise CheckError(f"release contains duplicate asset {name}")
        assets[name] = (url, digest)
    return assets


def _parse_checksums(body: bytes) -> dict[str, str]:
    """Parse a strict SHA256SUMS file."""
    digests: dict[str, str] = {}
    try:
        lines = body.decode("utf-8").splitlines()
    except UnicodeDecodeError as exc:
        raise CheckError("SHA256SUMS is not valid UTF-8") from exc
    for line in lines:
        if not line.strip():
            continue
        match = CHECKSUM_LINE.fullmatch(line.strip())
        if match is None:
            raise CheckError(f"malformed SHA256SUMS line: {line!r}")
        digest, name = match.groups()
        _safe_asset_name(name)
        previous = digests.setdefault(name, digest.lower())
        if previous != digest.lower():
            raise CheckError(f"SHA256SUMS has conflicting entries for {name}")
    if not digests:
        raise CheckError("SHA256SUMS is empty")
    return digests


def _is_verification_asset(name: str) -> bool:
    """Return whether ``name`` is metadata rather than a release payload."""
    return name == "SHA256SUMS" or name.endswith((".bundle", ".sigstore.json", ".intoto.jsonl"))


def verify_blob(asset: Path, bundle: Path, expected_identity: str) -> None:
    """Verify a Sigstore blob bundle for one downloaded release asset."""
    try:
        proc = subprocess.run(  # noqa: S603
            [  # noqa: S607
                "cosign",
                "verify-blob",
                "--bundle",
                str(bundle),
                str(asset),
                "--certificate-identity",
                expected_identity,
                "--certificate-oidc-issuer",
                "https://token.actions.githubusercontent.com",
            ],
            capture_output=True,
            text=True,
            timeout=DEFAULT_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise CheckError(f"cannot verify {asset.name}: {exc}") from exc
    if proc.returncode != 0:
        raise CheckError(f"signature verification failed for {asset.name}: {proc.stderr[-400:]}")


def fetch_release_assets(
    tag: str,
    owner: str,
    fetch: Callable[[str], bytes] = fetch_url,
    verify: Callable[[Path, Path, str], None] = verify_blob,
) -> Path:
    """Download a release into a temp dir with checksums and signatures."""
    api_url = f"https://api.github.com/repos/{owner}/releases/tags/{tag}"
    try:
        release = json.loads(fetch(api_url))
    except urllib.error.HTTPError as exc:
        raise CheckError(f"no release for tag {tag}: HTTP {exc.code}") from exc
    except (CheckError, json.JSONDecodeError) as exc:
        raise CheckError(f"release metadata for {tag} is invalid: {exc}") from exc
    assets = _release_assets(release)
    if "models.tar.gz" not in assets:
        raise CheckError(f"release {tag} has no models.tar.gz asset")
    out_dir = Path(tempfile.mkdtemp(prefix="vmafx-upgrade-"))
    try:
        checksum_url = assets.get("SHA256SUMS", (None, None))[0]
        checksums: dict[str, str] = {}
        if checksum_url is not None:
            checksum_body = fetch(checksum_url)
            checksums = _parse_checksums(checksum_body)
        downloaded = _download_assets(assets, checksums, out_dir, fetch)
        expected_identity = (
            f"https://github.com/{owner}/.github/workflows/supply-chain.yml@refs/tags/{tag}"
        )
        _verify_asset_bundles(downloaded, assets, out_dir, verify, expected_identity)
        return out_dir
    except BaseException:
        shutil.rmtree(out_dir, ignore_errors=True)
        raise


def _download_assets(
    assets: dict[str, tuple[str, str | None]],
    checksums: dict[str, str],
    out_dir: Path,
    fetch: Callable[[str], bytes],
) -> dict[str, Path]:
    """Download every non-manifest asset and require its checksum."""
    downloaded: dict[str, Path] = {}
    for name, (url, api_digest) in assets.items():
        if not _is_verification_asset(name) and name not in checksums and api_digest is None:
            raise CheckError(f"SHA256SUMS has no digest for {name}")
        target = out_dir / name
        body = fetch(url)
        target.write_bytes(body)
        expected_digest = checksums.get(name, api_digest)
        if expected_digest is not None:
            actual = hashlib.sha256(body).hexdigest()
            if actual != expected_digest:
                raise CheckError(f"digest mismatch for {name}")
        downloaded[name] = target
    return downloaded


def _verify_asset_bundles(
    downloaded: dict[str, Path],
    assets: dict[str, tuple[str, str | None]],
    out_dir: Path,
    verify: Callable[[Path, Path, str], None],
    expected_identity: str,
) -> None:
    """Require and verify one signature bundle for every release payload."""
    for name, target in downloaded.items():
        if _is_verification_asset(name):
            continue
        bundle_name = f"{name}.bundle"
        if bundle_name not in assets or bundle_name not in downloaded:
            raise CheckError(f"release asset {name} has no signed bundle")
        verify(target, out_dir / bundle_name, expected_identity)


def extract_model(archive: Path, workdir: Path) -> Path:
    """Extract and validate ``vmaf_v0.6.1.json`` from ``models.tar.gz``."""
    workdir.mkdir(parents=True, exist_ok=True)
    try:
        with tarfile.open(archive, "r:gz") as tar:
            member = next(
                (
                    item
                    for item in tar.getmembers()
                    if item.isfile() and Path(item.name).name == EXPECTED_MODEL
                ),
                None,
            )
            if member is None:
                raise CheckError(f"{archive.name} does not contain {EXPECTED_MODEL}")
            member.name = EXPECTED_MODEL
            tar.extract(member, workdir, filter="data")
    except (OSError, tarfile.TarError) as exc:
        raise CheckError(f"cannot extract {archive.name}: {exc}") from exc
    model = workdir / EXPECTED_MODEL
    try:
        document = json.loads(model.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise CheckError(f"extracted model is unreadable: {exc}") from exc
    if not isinstance(document, dict) or not document:
        raise CheckError("extracted model is not a non-empty JSON object")
    return model


def extract_previous_client(archive: Path, workdir: Path) -> Path:
    """Extract a non-empty executable previous-release ``vmaf`` binary."""
    workdir.mkdir(parents=True, exist_ok=True)
    try:
        if archive.name == "vmaf" and archive.is_file():
            shutil.copyfile(archive, workdir / "vmaf")
        else:
            with tarfile.open(archive, "r:*") as tar:
                member = next(
                    (
                        item
                        for item in tar.getmembers()
                        if item.isfile() and Path(item.name).name == "vmaf"
                    ),
                    None,
                )
                if member is None:
                    raise CheckError(f"{archive.name} does not contain the vmaf client binary")
                member.name = "vmaf"
                tar.extract(member, workdir, filter="data")
    except (OSError, tarfile.TarError) as exc:
        raise CheckError(f"cannot extract {archive.name}: {exc}") from exc
    client = workdir / "vmaf"
    if not client.is_file() or client.stat().st_size == 0:
        raise CheckError(f"extracted client from {archive.name} is empty")
    client.chmod(client.stat().st_mode | 0o111)
    if not os.access(client, os.X_OK):
        raise CheckError(f"extracted client from {archive.name} is not executable")
    return client


def _archive_has_client(archive: Path) -> bool:
    """Return whether an archive contains a regular ``vmaf`` member."""
    try:
        with tarfile.open(archive, "r:*") as tar:
            return any(
                item.isfile() and Path(item.name).name == "vmaf" for item in tar.getmembers()
            )
    except (OSError, tarfile.TarError):
        return False


def find_client_archive(previous_dir: Path, architecture: str | None = None) -> Path | None:
    """Find the previous CLI asset matching the local Docker architecture."""
    machine = (architecture or platform.machine()).lower()
    is_arm64 = machine in {"aarch64", "arm64"}
    is_x86_64 = machine in {"amd64", "x86_64", "x64"}
    standalone = previous_dir / "vmaf"
    if is_x86_64 and standalone.is_file():
        return standalone
    candidates = [
        path
        for path in sorted(previous_dir.iterdir())
        if path.name != "models.tar.gz"
        and tarfile.is_tarfile(path)
        and _archive_has_client(path)
        and not (is_x86_64 and "arm64" in path.name.lower())
        and not (is_arm64 and any(token in path.name.lower() for token in ("amd64", "x86_64")))
    ]
    if len(candidates) > 1:
        names = ", ".join(path.name for path in candidates)
        raise CheckError(f"multiple release archives contain vmaf: {names}")
    return candidates[0] if candidates else None


def pull_library(image: str, dest: Path) -> Path:
    """Copy the candidate image's ``libvmaf.so.3`` to ``dest``."""
    validate_image_reference(image)
    name = f"vmafx-upgrade-extract-{uuid.uuid4().hex}"
    try:
        created = subprocess.run(  # noqa: S603
            ["docker", "create", "--name", name, image],  # noqa: S607
            capture_output=True,
            text=True,
            timeout=DEFAULT_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise CheckError(f"docker create failed: {exc}") from exc
    if created.returncode != 0:
        raise CheckError(f"docker create failed: {created.stderr[-400:]}")
    try:
        copied = subprocess.run(  # noqa: S603
            ["docker", "cp", f"{name}:/usr/local/lib/libvmaf.so.3", str(dest)],  # noqa: S607
            capture_output=True,
            text=True,
            timeout=DEFAULT_TIMEOUT,
            check=False,
        )
        if copied.returncode != 0:
            raise CheckError(f"docker cp of libvmaf.so.3 failed: {copied.stderr[-400:]}")
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise CheckError(f"docker cp of libvmaf.so.3 failed: {exc}") from exc
    finally:
        subprocess.run(  # noqa: S603
            ["docker", "rm", "-f", name], capture_output=True, check=False  # noqa: S607
        )
    return dest


def check_old_client_on_new_library(
    image: str,
    client: Path,
    library: Path,
    run: Callable[..., str] = docker_run,
) -> str:
    """Run the previous client against the candidate image's library."""
    out = run(
        image,
        "--version",
        timeout=DEFAULT_TIMEOUT,
        docker_flags=[
            "-v",
            f"{client.parent}:/prev:ro",
            "-v",
            f"{library}:/usr/local/lib/libvmaf.so.3:ro",
            "--entrypoint",
            "/prev/vmaf",
        ],
    )
    if not out.strip():
        raise CheckError("previous client returned an empty version")
    return out.strip()


def _metric_value(metrics: object) -> float | None:
    """Read the VMAF metric from either current or legacy JSON shapes."""
    if isinstance(metrics, dict):
        value = metrics.get("vmaf")
    elif isinstance(metrics, list):
        value = next(
            (
                item.get("value")
                for item in metrics
                if isinstance(item, dict) and item.get("name") == "vmaf"
            ),
            None,
        )
    else:
        return None
    if (
        not isinstance(value, (int, float))
        or isinstance(value, bool)
        or not math.isfinite(float(value))
    ):
        return None
    return float(value)


def parse_scores(output: str) -> list[float]:
    """Extract per-frame VMAF scores from CLI JSON output."""
    try:
        document = json.loads(output)
    except json.JSONDecodeError as exc:
        raise CheckError(f"CLI output is not JSON: {exc}") from exc
    frames = (
        document
        if isinstance(document, list)
        else document.get("frames", []) if isinstance(document, dict) else []
    )
    if not isinstance(frames, list) or not frames:
        raise CheckError("CLI output has no per-frame scores (VMAF)")
    values: list[float] = []
    for index, frame in enumerate(frames):
        if not isinstance(frame, dict):
            raise CheckError(f"CLI frame {index} is malformed")
        value = _metric_value(frame.get("metrics"))
        if value is None:
            raise CheckError(f"CLI frame {index} has no finite VMAF score")
        values.append(value)
    return values


def compare_scores(old: list[float], new: list[float]) -> str:
    """Compare per-frame scores and return a concise equality detail."""
    if len(old) != len(new):
        raise CheckError(f"frame count differs: {len(old)} vs {len(new)}")
    worst = max(abs(a - b) for a, b in zip(old, new, strict=True))
    if worst != 0.0:
        raise CheckError(f"max frame difference {worst}")
    return f"{len(old)} frames, max difference 0"


def score_cli(
    image: str,
    reference: str,
    bitdepth: int,
    run: Callable[..., str] = docker_run,
    fixture: Path | None = None,
    client: Path | None = None,
) -> str:
    """Score one raw fixture with the candidate or previous client."""
    fixture_path = resolve_fixture(fixture)
    flags = ["-v", f"{fixture_path}:{reference}:ro"]
    entrypoint = "/prev/vmaf" if client is not None else "/usr/local/bin/vmaf"
    if client is not None:
        flags.extend(["-v", f"{client.parent}:/prev:ro"])
    flags.extend(["--entrypoint", entrypoint])
    return run(
        image,
        "--output",
        "json",
        "--width",
        str(FIXTURE_WIDTH),
        "--height",
        str(FIXTURE_HEIGHT),
        "-p",
        FIXTURE_PIXFMT,
        "-b",
        str(bitdepth),
        "-r",
        reference,
        "-d",
        reference,
        docker_flags=flags,
    )


def _line(lines: list[tuple[str, bool, str]], name: str, ok: bool, detail: str) -> None:
    """Append one result line."""
    lines.append((name, ok, detail))


def run_upgrade_checks(
    previous_dir: Path,
    image: str,
    run: Callable[..., str] = docker_run,
    fixture: Path | None = None,
    pull: Callable[[str, Path], Path] = pull_library,
) -> list[tuple[str, bool, str]]:
    """Run every upgrade check and return ``(name, ok, detail)`` tuples."""
    lines: list[tuple[str, bool, str]] = []
    client: Path | None = None
    fixture_path: Path | None = None
    client_error: str | None = None
    try:
        fixture_path = resolve_fixture(fixture)
        archive = find_client_archive(previous_dir)
        if archive is None:
            raise CheckError("previous release has no archive containing the vmaf client")
        client_dir = Path(tempfile.mkdtemp(prefix="vmafx-client-"))
        client = extract_previous_client(archive, client_dir)
    except CheckError as exc:
        fixture_path = None
        client_error = str(exc)
    try:
        if client is None or fixture_path is None:
            raise CheckError(client_error or "previous client setup failed")
        old = parse_scores(
            score_cli(image, FIXTURE_CONTAINER_PATH, FIXTURE_BITDEPTH, run, fixture_path, client)
        )
        new = parse_scores(
            score_cli(image, FIXTURE_CONTAINER_PATH, FIXTURE_BITDEPTH, run, fixture_path)
        )
        _line(lines, "reference pair scores match", True, compare_scores(old, new))
    except CheckError as exc:
        _line(lines, "reference pair scores match", False, str(exc))
    models = previous_dir / "models.tar.gz"
    try:
        if not models.is_file():
            raise CheckError("previous release has no models.tar.gz")
        model_dir = Path(tempfile.mkdtemp(prefix="vmafx-model-"))
        model = extract_model(models, model_dir)
        if fixture_path is None:
            raise CheckError(client_error or "fixture setup failed")
        run(
            image,
            "--output",
            "json",
            "--path",
            f"/mnt/model/{EXPECTED_MODEL}",
            "--width",
            str(FIXTURE_WIDTH),
            "--height",
            str(FIXTURE_HEIGHT),
            "-p",
            FIXTURE_PIXFMT,
            "-b",
            str(FIXTURE_BITDEPTH),
            "-r",
            FIXTURE_CONTAINER_PATH,
            "-d",
            FIXTURE_CONTAINER_PATH,
            docker_flags=[
                "-v",
                f"{model.parent}:/mnt/model:ro",
                "-v",
                f"{fixture_path}:{FIXTURE_CONTAINER_PATH}:ro",
                "--entrypoint",
                "/usr/local/bin/vmaf",
            ],
        )
        _line(
            lines, "previous model file readable", True, f"{EXPECTED_MODEL} scored by the new CLI"
        )
    except CheckError as exc:
        _line(lines, "previous model file readable", False, str(exc))
    try:
        if client is None:
            raise CheckError(client_error or "previous client setup failed")
        client_dir = client.parent
        library = pull(image, client_dir / "libvmaf.so.3")
        version = check_old_client_on_new_library(image, client, library, run=run)
        _line(lines, "previous client on new library", True, f"version {version}")
    except CheckError as exc:
        _line(lines, "previous client on new library", False, str(exc))
    if client is not None:
        shutil.rmtree(client.parent, ignore_errors=True)
    if "model_dir" in locals():
        shutil.rmtree(model_dir, ignore_errors=True)
    return lines


def main(argv: list[str] | None = None) -> int:
    """Parse arguments, run the check, and print every result."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--previous", required=True, help="previous release tag")
    parser.add_argument("--image", required=True, help="digest-qualified new image reference")
    parser.add_argument("--owner", default=DEFAULT_OWNER, help="repository publishing the tag")
    parser.add_argument(
        "--fixture", type=Path, help=f"raw YUV fixture (default: testdata/{FIXTURE_NAME})"
    )
    args = parser.parse_args(argv)
    try:
        validate_image_reference(args.image)
        previous_dir = fetch_release_assets(args.previous, args.owner)
        try:
            results = run_upgrade_checks(previous_dir, args.image, fixture=args.fixture)
        finally:
            shutil.rmtree(previous_dir, ignore_errors=True)
    except CheckError as exc:
        print(f"FAIL release setup: {exc}")
        return 1
    ok = True
    for name, passed, detail in results:
        print(f"{'ok' if passed else 'FAIL'} {name}: {detail}")
        ok = ok and passed
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
