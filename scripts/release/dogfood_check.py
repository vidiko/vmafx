#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Drive a digest-pinned production server image as a real client would."""

from __future__ import annotations

import argparse
import importlib
import json
import queue
import secrets
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import IO, Any, Callable

try:
    from . import upgrade_check as _upgrade
except ImportError:  # pragma: no cover - direct script execution
    _upgrade = importlib.import_module("upgrade_check")

FIXTURE_BITDEPTH = _upgrade.FIXTURE_BITDEPTH
FIXTURE_CONTAINER_PATH = _upgrade.FIXTURE_CONTAINER_PATH
FIXTURE_HEIGHT = _upgrade.FIXTURE_HEIGHT
FIXTURE_NAME = _upgrade.FIXTURE_NAME
FIXTURE_PIXFMT = _upgrade.FIXTURE_PIXFMT
FIXTURE_WIDTH = _upgrade.FIXTURE_WIDTH
UpgradeCheckError = _upgrade.CheckError
parse_scores = _upgrade.parse_scores
resolve_fixture = _upgrade.resolve_fixture
validate_image_reference = _upgrade.validate_image_reference

DEFAULT_PORT = 8080
DEFAULT_TIMEOUT = 600
DEFAULT_READY_TRIES = 30
MAX_READY_TRIES = 120
MAX_MCP_MESSAGES = 32
MAX_PORT = 65535
HTTP_OK = 200
HTTP_UNAUTHORIZED = 401
MCP_REQUEST_COUNT = 3


class CheckError(Exception):
    """A check failure suitable for a one-line report."""


def _as_check_error(exc: Exception) -> CheckError:
    """Convert a shared upgrade-check failure to this module's exception."""
    return CheckError(str(exc))


def _validate_image(image: str) -> None:
    """Validate an image and expose failures through this module's error type."""
    try:
        validate_image_reference(image)
    except UpgradeCheckError as exc:
        raise _as_check_error(exc) from exc


def docker_run(
    image: str,
    *args: str,
    timeout: int = DEFAULT_TIMEOUT,
    docker_flags: list[str] | None = None,
) -> str:
    """Run a command in a digest-pinned image and return stdout."""
    _validate_image(image)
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


def _fixture_mount(fixture: Path) -> list[str]:
    """Build the read-only fixture mount used by every container probe."""
    return ["-v", f"{fixture}:{FIXTURE_CONTAINER_PATH}:ro"]


def docker_start_server(
    image: str,
    port: int,
    token: str,
    fixture: Path | None = None,
) -> str:
    """Start a uniquely named, loopback-only server container."""
    _validate_image(image)
    if not 1 <= port <= MAX_PORT:
        raise CheckError(f"server port is outside 1..65535: {port}")
    if not token:
        raise CheckError("server token must not be empty")
    try:
        fixture_path = resolve_fixture(fixture)
    except UpgradeCheckError as exc:
        raise _as_check_error(exc) from exc
    name = f"vmafx-dogfood-{uuid.uuid4().hex}"
    command = [
        "docker",
        "run",
        "-d",
        "--name",
        name,
        "-p",
        f"127.0.0.1:{port}:8080",
        "-e",
        f"VMAFX_MCP_HTTP_TOKEN={token}",
        "-e",
        "VMAFX_MCP_HTTP_BIND=0.0.0.0",
        "-e",
        "VMAF_MCP_ALLOW=/mnt",
        *_fixture_mount(fixture_path),
        image,
    ]
    try:
        proc = subprocess.run(  # noqa: S603
            command,
            capture_output=True,
            text=True,
            timeout=DEFAULT_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        docker_stop(name)
        raise CheckError(f"docker run -d failed: {exc}") from exc
    if proc.returncode != 0:
        docker_stop(name)
        raise CheckError(f"docker run -d failed: {proc.stderr[-400:]}")
    return name


def docker_stop(name: str) -> None:
    """Remove only the container created by this check."""
    subprocess.run(  # noqa: S603
        ["docker", "rm", "-f", name], capture_output=True, check=False  # noqa: S607
    )


def http_post(
    url: str,
    token: str | None = None,
    body: dict[str, Any] | None = None,
    timeout: int = DEFAULT_TIMEOUT,
) -> tuple[int, str]:
    """POST JSON to ``url`` and return ``(status, body)``."""
    headers = {"Content-Type": "application/json"}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(  # noqa: S310
        url,
        data=json.dumps(body or {}).encode(),
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
            return response.status, response.read().decode()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode()
    except urllib.error.URLError as exc:
        raise CheckError(f"POST {url} failed: {exc}") from exc


def _read_line(stream: IO[str], timeout: int) -> str:
    """Read one line with a bounded wait while remaining portable to Windows."""
    result: queue.Queue[tuple[str | None, BaseException | None]] = queue.Queue(maxsize=1)

    def read() -> None:
        try:
            result.put((stream.readline(), None))
        except BaseException as exc:  # pragma: no cover - pipe failures are platform-specific
            result.put((None, exc))

    threading.Thread(target=read, daemon=True).start()
    try:
        line, error = result.get(timeout=timeout)
    except queue.Empty as exc:
        raise CheckError(f"MCP response did not arrive within {timeout}s") from exc
    if error is not None:
        raise CheckError(f"MCP response read failed: {error}")
    if not line:
        raise CheckError("MCP stdio server closed its output")
    return line


def _read_response(proc: subprocess.Popen[str], request_id: object) -> dict[str, Any]:
    """Read bounded JSON-RPC output until the response for ``request_id``."""
    if proc.stdout is None:
        raise CheckError("MCP stdio server has no stdout")
    for _ in range(MAX_MCP_MESSAGES):
        try:
            document = json.loads(_read_line(proc.stdout, DEFAULT_TIMEOUT))
        except json.JSONDecodeError as exc:
            raise CheckError(f"MCP response is not JSON: {exc}") from exc
        if isinstance(document, dict) and document.get("id") == request_id:
            return document
    raise CheckError(f"MCP response for request {request_id!r} was not received")


def _send_json(stream: IO[str], message: dict[str, Any]) -> None:
    """Write one newline-delimited JSON-RPC message."""
    try:
        stream.write(json.dumps(message) + "\n")
        stream.flush()
    except OSError as exc:
        raise CheckError(f"MCP request write failed: {exc}") from exc


def _validate_mcp_sequence(requests: list[dict[str, Any]]) -> None:
    """Require the release probe's initialize/list/call order."""
    if len(requests) > MAX_MCP_MESSAGES or len(requests) < MCP_REQUEST_COUNT:
        raise CheckError("MCP probe has an invalid message count")
    methods = [request.get("method") for request in requests]
    if methods[:3] != ["initialize", "tools/list", "tools/call"]:
        raise CheckError(f"MCP probe order is invalid: {methods[:3]!r}")
    call = requests[2].get("params", {})
    if not isinstance(call, dict) or call.get("name") != "vmaf_score":
        raise CheckError("MCP probe does not call vmaf_score through tools/call")


def mcp_stdio(
    image: str,
    requests: list[dict[str, Any]],
    fixture: Path | None = None,
) -> list[dict[str, Any]]:
    """Drive one interactive MCP session in protocol order."""
    _validate_image(image)
    _validate_mcp_sequence(requests)
    try:
        fixture_path = resolve_fixture(fixture)
    except UpgradeCheckError as exc:
        raise _as_check_error(exc) from exc
    command = [
        "docker",
        "run",
        "--rm",
        "-i",
        "--entrypoint",
        "/venv/bin/vmaf-mcp",
        "-e",
        "VMAF_MCP_ALLOW=/mnt",
        *_fixture_mount(fixture_path),
        image,
        "--transport",
        "stdio",
    ]
    try:
        proc = subprocess.Popen(  # noqa: S603
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
    except OSError as exc:
        raise CheckError(f"MCP stdio start failed: {exc}") from exc
    responses: list[dict[str, Any]] = []
    try:
        if proc.stdin is None:
            raise CheckError("MCP stdio server has no stdin")
        for request in requests:
            _send_json(proc.stdin, request)
            if "id" in request:
                response = _read_response(proc, request["id"])
                responses.append(response)
                if request.get("method") == "initialize":
                    _send_json(
                        proc.stdin, {"jsonrpc": "2.0", "method": "notifications/initialized"}
                    )
        proc.stdin.close()
        try:
            return_code = proc.wait(timeout=DEFAULT_TIMEOUT)
        except subprocess.TimeoutExpired as exc:
            proc.kill()
            proc.wait()
            raise CheckError("MCP stdio session did not exit before timeout") from exc
        if return_code != 0:
            stderr = proc.stderr.read()[-400:] if proc.stderr is not None else ""
            raise CheckError(f"MCP stdio session exited {return_code}: {stderr}")
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    return responses


def http_get(
    url: str,
    token: str | None = None,
    timeout: int = DEFAULT_TIMEOUT,
) -> tuple[int, str]:
    """GET ``url`` and return ``(status, body)``."""
    headers = {"Authorization": f"Bearer {token}"} if token is not None else {}
    request = urllib.request.Request(url, headers=headers)  # noqa: S310
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
            return response.status, response.read().decode()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode()


def wait_ready(
    url: str,
    tries: int = DEFAULT_READY_TRIES,
    token: str | None = None,
    get: Callable[..., tuple[int, str]] | None = None,
) -> None:
    """Poll readiness with bounded retries, including startup connection errors."""
    if not 1 <= tries <= MAX_READY_TRIES:
        raise CheckError(f"readiness tries must be between 1 and {MAX_READY_TRIES}")
    getter = get or http_get
    last_error = "no response"
    for attempt in range(tries):
        try:
            status, _ = getter(url, token=token)
            if status == HTTP_OK:
                return
            last_error = f"HTTP {status}"
        except (OSError, TimeoutError, urllib.error.URLError) as exc:
            last_error = str(exc)
        if attempt + 1 < tries:
            time.sleep(1.0)
    raise CheckError(f"/readyz never answered {HTTP_OK} after {tries} tries ({last_error})")


def _score_from_payload(payload: object, source: str) -> float:
    """Read a pooled or frame VMAF score from a scoring JSON payload."""
    if not isinstance(payload, dict):
        raise CheckError(f"{source} response carries no score")
    direct = payload.get("score", payload.get("vmaf"))
    if isinstance(direct, (int, float)) and not isinstance(direct, bool):
        return float(direct)
    pooled = payload.get("pooled_metrics")
    if isinstance(pooled, dict):
        value = pooled.get("vmaf")
        if isinstance(value, dict) and isinstance(value.get("mean"), (int, float)):
            return float(value["mean"])
        if isinstance(value, (int, float)):
            return float(value)
    frames = payload.get("frames")
    if isinstance(frames, list):
        values = []
        for frame in frames:
            if isinstance(frame, dict) and isinstance(frame.get("metrics"), dict):
                value = frame["metrics"].get("vmaf")
                if isinstance(value, (int, float)):
                    values.append(float(value))
        if values:
            return sum(values) / len(values)
    raise CheckError(f"{source} response carries no score")


def score_from_response(response: dict[str, Any], source: str) -> float:
    """Read a score from an MCP response's text content."""
    content = response.get("result", {}).get("content", [])
    if not isinstance(content, list):
        raise CheckError(f"{source} response carries no score")
    for item in content:
        if not isinstance(item, dict):
            continue
        text = item.get("text", "")
        if not isinstance(text, str):
            continue
        try:
            payload = json.loads(text)
        except json.JSONDecodeError:
            continue
        try:
            return _score_from_payload(payload, source)
        except CheckError:
            continue
    raise CheckError(f"{source} response carries no score")


def _mcp_result(response: dict[str, Any], source: str) -> dict[str, Any]:
    """Require a successful JSON-RPC result from an MCP response."""
    error = response.get("error")
    if error is not None:
        raise CheckError(f"{source} response returned an error: {error}")
    result = response.get("result")
    if not isinstance(result, dict):
        raise CheckError(f"{source} response has no result")
    return result


def _validate_mcp_responses(responses: list[dict[str, Any]]) -> None:
    """Validate initialization and discovery before consuming the score."""
    if len(responses) < MCP_REQUEST_COUNT:
        raise CheckError(f"MCP stdio session returned fewer than {MCP_REQUEST_COUNT} responses")
    initialize = _mcp_result(responses[0], "MCP initialize")
    if not isinstance(initialize.get("protocolVersion"), str):
        raise CheckError("MCP initialize response has no protocol version")
    listing = _mcp_result(responses[1], "MCP tools/list")
    tools = listing.get("tools")
    if not isinstance(tools, list) or not any(
        isinstance(tool, dict) and tool.get("name") == "vmaf_score" for tool in tools
    ):
        raise CheckError("MCP tools/list does not advertise vmaf_score")
    _mcp_result(responses[2], "MCP tools/call")


def _http_score(text: str) -> float:
    """Parse the direct JSON response from ``POST /v1/score``."""
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        raise CheckError(f"HTTP response is not JSON: {exc}") from exc
    return _score_from_payload(payload, "HTTP")


def _score_request() -> dict[str, Any]:
    """Return the shared raw-YUV request shape for HTTP and MCP."""
    return {
        "reference": FIXTURE_CONTAINER_PATH,
        "distorted": FIXTURE_CONTAINER_PATH,
        "width": FIXTURE_WIDTH,
        "height": FIXTURE_HEIGHT,
        "pixfmt": FIXTURE_PIXFMT,
        "bitdepth": FIXTURE_BITDEPTH,
    }


def _mcp_requests() -> list[dict[str, Any]]:
    """Return the initialize, discovery, and scoring requests."""
    return [
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "vmafx-release-dogfood", "version": "1"},
            },
        },
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "name": "vmaf_score",
                "arguments": {
                    "ref": FIXTURE_CONTAINER_PATH,
                    "dis": FIXTURE_CONTAINER_PATH,
                    "width": FIXTURE_WIDTH,
                    "height": FIXTURE_HEIGHT,
                    "pixfmt": FIXTURE_PIXFMT,
                    "bitdepth": FIXTURE_BITDEPTH,
                },
            },
        },
    ]


def run_dogfood_checks(
    image: str,
    port: int,
    token: str | None,
    run: Callable[..., str] = docker_run,
    post: Callable[..., tuple[int, str]] = http_post,
    get: Callable[..., tuple[int, str]] = http_get,
    stdio: Callable[..., list[dict[str, Any]]] = mcp_stdio,
    start: Callable[..., str] = docker_start_server,
    stop: Callable[[str], None] = docker_stop,
    ready_tries: int = DEFAULT_READY_TRIES,
    fixture: Path | None = None,
) -> list[tuple[str, bool, str]]:
    """Run every dogfood check and return ``(name, ok, detail)`` tuples."""
    lines: list[tuple[str, bool, str]] = []
    try:
        fixture_path = resolve_fixture(fixture)
    except UpgradeCheckError as exc:
        return [("dogfood checks", False, str(exc))]
    auth_token = token or secrets.token_urlsafe(32)
    base = f"http://127.0.0.1:{port}"
    container: str | None = None
    try:
        container = start(image, port, auth_token, fixture=fixture_path)
        try:
            wait_ready(f"{base}/readyz", tries=ready_tries, token=auth_token, get=get)
            lines.append(("server /readyz", True, "ready"))
        except CheckError as exc:
            lines.append(("server /readyz", False, str(exc)))
            return lines
        body = _score_request()
        status, text = post(f"{base}/v1/score", token=auth_token, body=body)
        lines.append(("HTTP score with token", status == HTTP_OK, f"status {status}"))
        http_score = _http_score(text) if status == HTTP_OK else None
        status_noauth, _ = post(f"{base}/v1/score", body=body)
        lines.append(
            (
                "HTTP score without token rejected",
                status_noauth == HTTP_UNAUTHORIZED,
                f"status {status_noauth}",
            )
        )
        responses = stdio(image, _mcp_requests(), fixture=fixture_path)
        _validate_mcp_responses(responses)
        mcp_score = score_from_response(responses[-1], "MCP stdio")
        if http_score is not None and mcp_score != http_score:
            raise CheckError(f"MCP score {mcp_score} != HTTP score {http_score}")
        lines.append(("MCP stdio score equals HTTP score", True, f"{mcp_score}"))
        cli_out = run(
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
            str(FIXTURE_BITDEPTH),
            "-r",
            FIXTURE_CONTAINER_PATH,
            "-d",
            FIXTURE_CONTAINER_PATH,
            docker_flags=[*_fixture_mount(fixture_path), "--entrypoint", "/usr/local/bin/vmaf"],
        )
        cli_scores = parse_scores(cli_out)
        cli_score = sum(cli_scores) / len(cli_scores)
        if cli_score != mcp_score:
            raise CheckError(f"CLI score {cli_score} != MCP score {mcp_score}")
        lines.append(("CLI score equals MCP score", True, f"{cli_score}"))
    except CheckError as exc:
        lines.append(("dogfood checks", False, str(exc)))
    finally:
        if container is not None:
            stop(container)
    return lines


def main(argv: list[str] | None = None) -> int:
    """Parse arguments, run the check, and print every result."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", required=True, help="digest-qualified server image reference")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help="loopback host port to bind")
    parser.add_argument("--token", help="explicit bearer token (default: random per run)")
    parser.add_argument(
        "--fixture", type=Path, help=f"raw YUV fixture (default: testdata/{FIXTURE_NAME})"
    )
    args = parser.parse_args(argv)
    try:
        _validate_image(args.image)
    except CheckError as exc:
        print(f"FAIL release setup: {exc}")
        return 1
    ok = True
    for name, passed, detail in run_dogfood_checks(
        args.image, args.port, args.token, fixture=args.fixture
    ):
        print(f"{'ok' if passed else 'FAIL'} {name}: {detail}")
        ok = ok and passed
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
