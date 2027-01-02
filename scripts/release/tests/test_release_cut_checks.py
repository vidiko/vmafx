# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Positive, negative and boundary cases for the release cut checks.

`upgrade_check` and `dogfood_check` are driven through their module-level
wrappers, so every case here runs without Docker or network access: a
matching pair passes, a planted score drift fails, a missing bearer token is
rejected, and the previous-release asset fetch refuses a bad digest, a
missing `models.tar.gz` and a missing tag.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import sys
import tarfile
import tempfile
import unittest
import urllib.error
from collections.abc import Callable
from email.message import Message
from pathlib import Path
from typing import Any, Iterator

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from scripts.release import dogfood_check, upgrade_check  # noqa: E402


def cli_output(scores: list[float]) -> str:
    """A CLI --output json document with one metric per frame."""
    return json.dumps({"frames": [{"metrics": {"vmaf": s}} for s in scores]})


def mcp_response(score: float) -> dict[str, Any]:
    """An MCP vmaf_score response carrying the score in JSON content."""
    return {
        "id": 3,
        "result": {"content": [{"type": "text", "text": json.dumps({"score": score})}]},
    }


def make_model_tar(directory: Path, name: str = "models.tar.gz") -> Path:
    """Write a models.tar.gz carrying vmaf_v0.6.1.json into `directory`."""
    path = directory / name
    with tarfile.open(path, "w:gz") as tar:
        payload = json.dumps({"name": "vmaf_v0.6.1"}).encode()
        info = tarfile.TarInfo(name="vmaf_v0.6.1.json")
        info.size = len(payload)
        tar.addfile(info, io.BytesIO(payload))
    return path


def make_client_tar(directory: Path, name: str = "vmafx-linux.tar.gz") -> Path:
    """Write a native-looking archive carrying an executable client."""
    path = directory / name
    with tarfile.open(path, "w:gz") as tar:
        payload = b"#!/bin/sh\necho vmafx 9.9\n"
        info = tarfile.TarInfo(name="bin/vmaf")
        info.size = len(payload)
        info.mode = 0o755
        tar.addfile(info, io.BytesIO(payload))
    return path


class CompareScoresTest(unittest.TestCase):
    def test_matching_pair_passes_with_zero_difference(self) -> None:
        detail = upgrade_check.compare_scores([1.0, 2.0], [1.0, 2.0])
        self.assertEqual(detail, "2 frames, max difference 0")

    def test_frame_count_mismatch_fails(self) -> None:
        with self.assertRaises(upgrade_check.CheckError):
            upgrade_check.compare_scores([1.0], [1.0, 2.0])

    def test_planted_drift_fails(self) -> None:
        with self.assertRaisesRegex(upgrade_check.CheckError, "max frame difference"):
            upgrade_check.compare_scores([1.0, 2.0], [1.0, 2.5])


class ParseScoresTest(unittest.TestCase):
    def test_round_trip(self) -> None:
        self.assertEqual(upgrade_check.parse_scores(cli_output([3.0, 4.0])), [3.0, 4.0])

    def test_empty_output_fails(self) -> None:
        with self.assertRaisesRegex(upgrade_check.CheckError, "no per-frame scores"):
            upgrade_check.parse_scores(json.dumps({"frames": []}))


class FetchReleaseAssetsTest(unittest.TestCase):
    def release_body(self, names: list[str]) -> bytes:
        return json.dumps(
            {"assets": [{"name": n, "browser_download_url": f"https://x/{n}"} for n in names]}
        ).encode()

    def release_fetch(self, names: list[str], bodies: dict[str, bytes]) -> Callable[[str], bytes]:
        release_url = "https://api.github.com/repos/o/o/releases/tags/v9.9.9"
        body_map = {release_url: self.release_body(names)}
        body_map.update({f"https://x/{name}": body for name, body in bodies.items()})
        return lambda url: body_map[url]

    def test_missing_models_tar_gz_fails(self) -> None:
        fetch = lambda url: self.release_body(["SHA256SUMS"])  # noqa: E731
        with self.assertRaisesRegex(upgrade_check.CheckError, "no models.tar.gz"):
            upgrade_check.fetch_release_assets("v9.9.9", "o/o", fetch=fetch)

    def test_no_release_fails(self) -> None:
        def fetch(url: str) -> bytes:
            raise urllib.error.HTTPError(url, 404, "not found", Message(), io.BytesIO(b"{}"))

        with self.assertRaisesRegex(upgrade_check.CheckError, "HTTP 404"):
            upgrade_check.fetch_release_assets("v9.9.9", "o/o", fetch=fetch)

    def test_digest_mismatch_fails(self) -> None:
        model_payload = b"model-bytes"
        release_url = "https://api.github.com/repos/o/o/releases/tags/v9.9.9"
        body_map = {
            release_url: self.release_body(["models.tar.gz", "models.tar.gz.bundle", "SHA256SUMS"]),
            "https://x/models.tar.gz": model_payload,
            "https://x/models.tar.gz.bundle": b"bundle",
            "https://x/SHA256SUMS": f"{'0' * 64}  models.tar.gz\n".encode(),
        }
        fetch = lambda url: body_map.get(url, b"")  # noqa: E731
        with self.assertRaisesRegex(upgrade_check.CheckError, "digest mismatch"):
            upgrade_check.fetch_release_assets("v9.9.9", "o/o", fetch=fetch)

    def test_asset_path_traversal_fails_before_write(self) -> None:
        def fetch(url: str) -> bytes:
            return self.release_body(["models.tar.gz", "../escape", "SHA256SUMS"])

        with self.assertRaisesRegex(upgrade_check.CheckError, "basename"):
            upgrade_check.fetch_release_assets("v9.9.9", "o/o", fetch=fetch)

    def test_missing_asset_digest_fails_closed(self) -> None:
        model = b"model"
        fetch = self.release_fetch(
            ["models.tar.gz", "models.tar.gz.bundle", "extra.tar.gz", "SHA256SUMS"],
            {
                "models.tar.gz": model,
                "models.tar.gz.bundle": b"bundle",
                "extra.tar.gz": b"extra",
                "SHA256SUMS": hashlib.sha256(model).hexdigest().encode() + b"  models.tar.gz\n",
            },
        )
        with self.assertRaisesRegex(upgrade_check.CheckError, "no digest"):
            upgrade_check.fetch_release_assets("v9.9.9", "o/o", fetch=fetch)

    def test_github_api_digests_are_verified(self) -> None:
        model = b"model"
        bundle = b"bundle"
        release_url = "https://api.github.com/repos/o/o/releases/tags/v9.9.9"
        release = {
            "assets": [
                {
                    "name": "models.tar.gz",
                    "browser_download_url": "https://x/models.tar.gz",
                    "digest": f"sha256:{hashlib.sha256(model).hexdigest()}",
                },
                {
                    "name": "models.tar.gz.bundle",
                    "browser_download_url": "https://x/models.tar.gz.bundle",
                    "digest": f"sha256:{hashlib.sha256(bundle).hexdigest()}",
                },
                {
                    "name": "SHA256SUMS",
                    "browser_download_url": "https://x/SHA256SUMS",
                },
            ]
        }
        body_map = {
            release_url: json.dumps(release).encode(),
            "https://x/models.tar.gz": model,
            "https://x/models.tar.gz.bundle": bundle,
            "https://x/SHA256SUMS": hashlib.sha256(model).hexdigest().encode()
            + b"  models.tar.gz\n",
        }
        verified: list[tuple[str, str]] = []

        def verify(asset: Path, signature: Path, identity: str) -> None:
            verified.append((asset.name, identity))

        out = upgrade_check.fetch_release_assets(
            "v9.9.9", "o/o", fetch=body_map.__getitem__, verify=verify
        )
        try:
            self.assertEqual((out / "models.tar.gz").read_bytes(), model)
            self.assertEqual(
                verified,
                [
                    (
                        "models.tar.gz",
                        "https://github.com/o/o/.github/workflows/supply-chain.yml@refs/tags/v9.9.9",
                    )
                ],
            )
        finally:
            shutil.rmtree(out, ignore_errors=True)


class ExtractModelTest(unittest.TestCase):
    def test_client_asset_matches_architecture(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            standalone = directory / "vmaf"
            standalone.write_bytes(b"x86-client")
            arm_archive = make_client_tar(directory, "vmafx-linux-arm64.tar.gz")
            self.assertEqual(upgrade_check.find_client_archive(directory, "x86_64"), standalone)
            self.assertEqual(upgrade_check.find_client_archive(directory, "aarch64"), arm_archive)

    def test_extracts_the_expected_model(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            archive = make_model_tar(Path(tmp))
            out = Path(tmp) / "out"
            out.mkdir()
            model = upgrade_check.extract_model(archive, out)
            self.assertEqual(model.name, upgrade_check.EXPECTED_MODEL)
            self.assertEqual(json.loads(model.read_text()), {"name": "vmaf_v0.6.1"})

    def test_extracts_the_client_binary(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            archive = make_client_tar(Path(tmp))
            out = Path(tmp) / "out"
            out.mkdir()
            client = upgrade_check.extract_previous_client(archive, out)
            self.assertEqual(client.name, "vmaf")
            self.assertEqual(client.read_bytes(), b"#!/bin/sh\necho vmafx 9.9\n")
            self.assertTrue(os.name == "nt" or os.access(client, os.X_OK))

    def test_missing_client_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / "cli.tar.gz"
            with tarfile.open(archive, "w:gz") as tar:
                info = tarfile.TarInfo(name="lib/libvmaf.so.3")
                payload = b"\x7fELF"
                info.size = len(payload)
                tar.addfile(info, io.BytesIO(payload))
            out = Path(tmp) / "out"
            out.mkdir()
            with self.assertRaisesRegex(upgrade_check.CheckError, "does not contain"):
                upgrade_check.extract_previous_client(archive, out)

    def test_missing_model_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / "models.tar.gz"
            with tarfile.open(archive, "w:gz") as tar:
                info = tarfile.TarInfo(name="other.json")
                payload = b"{}"
                info.size = len(payload)
                tar.addfile(info, io.BytesIO(payload))
            out = Path(tmp) / "out"
            out.mkdir()
            with self.assertRaisesRegex(upgrade_check.CheckError, "does not contain"):
                upgrade_check.extract_model(archive, out)


class RunUpgradeChecksTest(unittest.TestCase):
    def test_matching_pair_lines_are_ok(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            make_model_tar(Path(tmp))
            make_client_tar(Path(tmp))

            def run(img: str, *args: object, **kwargs: object) -> str:
                return cli_output([5.0, 6.0])

            def pull(img: str, destination: Path) -> Path:
                destination.write_bytes(b"library")
                return destination

            lines = upgrade_check.run_upgrade_checks(Path(tmp), "new:img", run=run, pull=pull)
            self.assertTrue(all(ok for _, ok, _ in lines))
            self.assertIn(
                ("reference pair scores match", True, "2 frames, max difference 0"),
                [(n, o, d) for n, o, d in lines],
            )

    def test_planted_drift_fails_the_score_line(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            make_model_tar(Path(tmp))
            make_client_tar(Path(tmp))
            outputs = iter([cli_output([5.0, 6.0]), cli_output([5.0, 7.0])])

            def run(img: str, *args: object, **kwargs: object) -> str:
                return next(outputs, cli_output([5.0, 7.0]))

            def pull(img: str, destination: Path) -> Path:
                destination.write_bytes(b"library")
                return destination

            lines = upgrade_check.run_upgrade_checks(Path(tmp), "new:img", run=run, pull=pull)
            score_lines = [(n, o) for n, o, _ in lines if n == "reference pair scores match"]
            self.assertEqual(score_lines, [("reference pair scores match", False)])

    def test_missing_client_is_recorded_as_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            make_model_tar(Path(tmp))

            def run(img: str, *args: object, **kwargs: object) -> str:
                return cli_output([5.0])

            lines = upgrade_check.run_upgrade_checks(Path(tmp), "new:img", run=run)
            self.assertIn(
                (
                    "previous client on new library",
                    False,
                    "previous release has no archive containing the vmaf client",
                ),
                lines,
            )


class RunDogfoodChecksTest(unittest.TestCase):
    def test_image_validation_uses_dogfood_error_type(self) -> None:
        with self.assertRaises(dogfood_check.CheckError):
            dogfood_check._validate_image("registry.example/vmafx:latest")

    def fake_stack(
        self,
        http_score: float,
        mcp_score: float,
        cli_score: float,
        http_status: int = 200,
        ready: int = 200,
    ) -> tuple[Any, ...]:
        containers: list[str] = []

        def start(image: str, port: int, token: str, fixture: Path) -> str:
            name = f"fake-{len(containers)}"
            containers.append(name)
            return name

        def stop(name: str) -> None:
            if name in containers:
                containers.remove(name)

        def get(url: str, token: str | None = None) -> tuple[int, str]:
            return ready, ""

        def post(
            url: str, token: str | None = None, body: dict[str, Any] | None = None
        ) -> tuple[int, str]:
            if "v1/score" in url and token is None:
                return 401, "Unauthorized"
            return http_status, json.dumps({"score": http_score})

        def stdio(
            image: str, requests: list[dict[str, Any]], fixture: Path
        ) -> list[dict[str, Any]]:
            self.assertEqual(
                [request["method"] for request in requests],
                ["initialize", "tools/list", "tools/call"],
            )
            self.assertEqual(requests[-1]["params"]["name"], "vmaf_score")
            return [
                {"id": 1, "result": {"protocolVersion": "2025-06-18"}},
                {"id": 2, "result": {"tools": [{"name": "vmaf_score"}]}},
                mcp_response(mcp_score),
            ]

        def run(image: str, *a: object, **k: object) -> str:
            return cli_output([cli_score])

        return start, stop, get, post, stdio, run, containers

    def lines(
        self,
        start: Callable[..., Any],
        stop: Callable[..., Any],
        get: Callable[..., Any],
        post: Callable[..., Any],
        stdio: Callable[..., Any],
        run: Callable[..., Any],
    ) -> list[tuple[str, bool, str]]:
        return dogfood_check.run_dogfood_checks(
            "img:ref",
            8080,
            "tok",
            run=run,
            post=post,
            get=get,
            stdio=stdio,
            start=start,
            stop=stop,
            ready_tries=1,
        )

    def test_matching_surface_scores_pass(self) -> None:
        start, stop, get, post, stdio, run, containers = self.fake_stack(7.0, 7.0, 7.0)
        lines = self.lines(start, stop, get, post, stdio, run)
        ok_names = {n for n, ok, _ in lines if ok}
        self.assertIn("server /readyz", ok_names)
        self.assertIn("HTTP score with token", ok_names)
        self.assertIn("HTTP score without token rejected", ok_names)
        self.assertIn("MCP stdio score equals HTTP score", ok_names)
        self.assertIn("CLI score equals MCP score", ok_names)
        self.assertEqual(containers, [], "the server container must be cleaned up")

    def test_planted_score_drift_fails(self) -> None:
        start, stop, get, post, stdio, run, _ = self.fake_stack(7.0, 8.0, 8.0)
        lines = self.lines(start, stop, get, post, stdio, run)
        failed = [(n, d) for n, ok, d in lines if not ok]
        self.assertTrue(failed, "a score drift must fail a check")
        self.assertTrue(any("!= " in d for _, d in failed), lines)

    def test_mcp_initialize_error_fails(self) -> None:
        with self.assertRaisesRegex(dogfood_check.CheckError, "MCP initialize response returned"):
            dogfood_check._validate_mcp_responses(
                [
                    {"id": 1, "error": {"message": "unsupported"}},
                    {"id": 2, "result": {"tools": [{"name": "vmaf_score"}]}},
                    mcp_response(7.0),
                ]
            )

    def test_mcp_tool_discovery_requires_score_tool(self) -> None:
        with self.assertRaisesRegex(dogfood_check.CheckError, "does not advertise vmaf_score"):
            dogfood_check._validate_mcp_responses(
                [
                    {"id": 1, "result": {"protocolVersion": "2025-06-18"}},
                    {"id": 2, "result": {"tools": []}},
                    mcp_response(7.0),
                ]
            )

    def test_missing_token_is_rejected(self) -> None:
        start, stop, get, post, stdio, run, _ = self.fake_stack(7.0, 7.0, 7.0)
        lines = self.lines(start, stop, get, post, stdio, run)
        rejected = [(n, ok) for n, ok, _ in lines if n == "HTTP score without token rejected"]
        self.assertEqual(rejected, [("HTTP score without token rejected", True)])

    def test_unready_server_fails_fast(self) -> None:
        start, stop, get, post, stdio, run, containers = self.fake_stack(7.0, 7.0, 7.0, ready=503)
        lines = self.lines(start, stop, get, post, stdio, run)
        self.assertIn(("server /readyz", False), [(n, ok) for n, ok, _ in lines])
        self.assertEqual(containers, [])

    def test_start_failure_is_recorded(self) -> None:
        def start(*args: object, **kwargs: object) -> str:
            raise dogfood_check.CheckError("startup failed")

        lines = dogfood_check.run_dogfood_checks("img:ref", 8080, "tok", start=start, ready_tries=1)
        self.assertEqual(lines, [("dogfood checks", False, "startup failed")])


class ReadinessTest(unittest.TestCase):
    def test_connection_refused_is_retried(self) -> None:
        attempts: Iterator[BaseException | tuple[int, str]] = iter([urllib_error(), (200, "ready")])

        def get(url: str, token: str | None = None) -> tuple[int, str]:
            value = next(attempts)
            if isinstance(value, BaseException):
                raise value
            return value

        dogfood_check.wait_ready("http://127.0.0.1/readyz", tries=2, get=get)


def urllib_error() -> BaseException:
    """Return a transient error without relying on a live socket."""
    return urllib.error.URLError("connection refused")


if __name__ == "__main__":
    unittest.main()
