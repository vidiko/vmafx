#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Check that every documented container image and release download exists.

    python3 scripts/docs/check_documented_downloads.py

Reads ``README.md`` and ``docs/**/*.md`` (without the record pages in
``SKIPPED_PATHS``), collects ``ghcr.io`` and ``docker.io`` references that
carry a tag or a digest, and GitHub release download addresses.

Variables are replaced first, as a shell would do it: ``$tag`` stands for the
value the page set last before that line, or for the first later one when the
page sets it below. A value that is itself a placeholder (``tag=vX.Y.Z``) does
not count. A page that sets variables of a compose file under ``deploy/`` names
that file's images with those values: a compose command takes the values above it.

Each image is looked up with an anonymous registry token and a manifest
``HEAD``, each download with a ``HEAD`` that follows redirects.

Exit status: 0 when every reference resolves, 1 when one does not (or a release
pull request would rewrite it), 2 when a server cannot be reached after the
retries, a page cannot be read, or no reference is found at all.
"""

from __future__ import annotations

import argparse
import fnmatch
import http.client
import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from scripts.ci.ci_tier import HTTPS_OPENER  # noqa: E402 (needs ROOT on sys.path)

TIMEOUT_S = 20.0
MAX_TRIES = 3
PAUSES_S = (1.0, 3.0)
MAX_REDIRECTS = 5
MAX_TOKEN_BYTES = 65_536
NOT_FOUND = 404
FORBIDDEN = 403
RETRIED = (408, 429)
SERVER_ERRORS = 500
REDIRECTS = (301, 302, 303, 307, 308)
NOT_PUBLIC = (401, FORBIDDEN)

# Record pages: they quote names as they were, so a name that is gone is correct there.
SKIPPED_PATHS = {
    "docs/adr/": "decision records describe the state at the time of the decision",
    "docs/changelog-archive/": "released changelog entries are not rewritten",
    "docs/research/": "research digests record what was measured on their date",
    "docs/state.md": "the state ledger records past defects with the names they had",
    "docs/state.d/": "fragments of the state ledger",
    "docs/rebase-notes": "rebase notes record what a past change touched",
}

# Forms that stand for a value the reader fills in. Nothing else is skipped.
PLACEHOLDERS = (
    re.compile(r"<"),  # <tag>, <VERSION>, <digest>
    re.compile(r"\$"),  # $tag of a page that gives it no value, $(command)
    re.compile(r"vX\.Y\.Z"),
    re.compile(r"(?:[:/]|sha256:[0-9a-f]*)(?:\.\.\.|…)"),
    re.compile(r":\*$"),  # every tag of one image
    re.compile(r"sha256:DIGEST$"),
)

# Exceptions are pairs: LOCAL_BUILDS names a tag of one image, HISTORICAL a tag on one page.
_OURS = "ghcr.io/vidiko/vmafx"
_E2E = "built and loaded by the kind test (docs/k8s/integration-tests.md)"

# Names the documented commands build on the reader's machine; no registry has them.
LOCAL_BUILDS = {
    (f"{_OURS}-operator", "dev"): "docker build -t in docs/backends/operator.md",
    (f"{_OURS}-controller", "e2e-test"): _E2E,
    (f"{_OURS}-e2e-driver", "e2e-test"): _E2E,
    (f"{_OURS}-node", "e2e-test"): _E2E,
    (f"{_OURS}-operator", "e2e-test"): _E2E,
    (f"{_OURS}-server", "e2e-test"): _E2E,
    ("docker.io/library/vmaf-sycl-arc-runner", "local"): "built on the self-hosted runner host",
}

# Tags of withdrawn images a page mentions as history, allowed on that page only.
HISTORICAL = {
    ("docs/licensing.md", "v1.0.0-rc.1-rocm10"): (
        "the page reports this image as withdrawn on 2026-10-04 (ADR-1578)"
    ),
}

_STOP = r"\s\"'`()\[\]|,\\"
IMAGE_RE = re.compile(
    rf"(?<![\w.-])(?:ghcr|docker)\.io/[^{_STOP}:@?#]+"
    rf"(?::[^{_STOP}@/]+(?:@[^{_STOP}]+)?|@[^{_STOP}]+)"
)
DOWNLOAD_RE = re.compile(
    rf"https?://github\.com/[^{_STOP}/]+/[^{_STOP}/]+/releases/"
    rf"(?:download/[^{_STOP}/]+|latest/download)/[^{_STOP}]+"
)
RELEASE_MARKER = "x-release-please"

# HTML that may touch a reference in Markdown; `<tag>` and other placeholders are not in it.
HTML_RE = re.compile(r"</?(?:a|b|br|code|dd|dt|em|i|kbd|li|p|pre|span|strong|td|th|tr)\b[^>]*>")

# `name=value` (also after `export`), `$env:NAME = "value"`, `set -x NAME value`, `NAME: value`.
_NAME = r"[A-Za-z_]\w*"
ASSIGNMENT_RE = re.compile(
    rf"(?:(?<![\w.?&/-])(?:\$env:|\$)?({_NAME})(?:=| = )"
    rf"|\bset (?:-\w+ )+({_NAME}) "
    rf"|^\s*(?:- )?({_NAME}): +)[\"']?([^{_STOP}]+)"
)
# `$name`, `$env:name`, `${name}` and `${name:-default}`. A default may name another
# variable, `${a:-${b:-${c}}}`: the pattern takes two such levels with their braces,
# and each pass of `substitute` opens one.
_DEFAULT = r"(?:[^{}]|\{(?:[^{}]|\{[^{}]*\})*\})*"
VARIABLE_RE = re.compile(rf"\$(?:env:)?(?:({_NAME})|\{{({_NAME})(?::?[-?]({_DEFAULT}))?\}})")
DEFAULT_RE = re.compile(rf"\$\{{{_NAME}:?-")
MAX_NESTING = 3
# The compose files, in the words of the `docs` selector in .github/ci-impact.json, so
# that the check reads exactly the files that start it. `*` also matches a `/`.
COMPOSE_FILES = "deploy/*compose*.y*ml"
# Names `docker compose` finds without `-f`, so a page may name only their directory.
DEFAULT_COMPOSE_NAMES = {
    f"{stem}.{end}" for stem in ("compose", "docker-compose") for end in ("yaml", "yml")
}
COMPOSE_COMMAND_RE = re.compile(r"\bdocker[ -]compose\b")
# The value may follow on the next line: `image: >-` and `image: |` are block scalars.
COMPOSE_IMAGE_RE = re.compile(
    r"^\s*image:\s*(?:[>|][-+\d]*[ \t]*(?:#.*)?\n\s*)?[\"']?(.+?)[\"']?\s*(?:#.*)?$", re.M
)

REGISTRIES = {
    "ghcr.io": ("https://ghcr.io/token?service=ghcr.io", "https://ghcr.io"),
    "docker.io": (
        "https://auth.docker.io/token?service=registry.docker.io",
        "https://registry-1.docker.io",
    ),
}
MANIFEST_TYPES = ", ".join(
    (
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.docker.distribution.manifest.v2+json",
    )
)


class Unreachable(RuntimeError):
    """A server gave no answer that says whether the reference exists."""

    findings: tuple[str, ...] = ()  # what the check had found before


class Missing(RuntimeError):
    """A server answered that the reference cannot be fetched."""


@dataclass(frozen=True)
class Reference:
    """One occurrence of an image or download address in a page."""

    path: str
    line: int
    text: str
    release_marked: bool = False


@dataclass(frozen=True)
class Assignment:
    """One value a page gives to a variable."""

    line: int
    name: str
    value: str


@dataclass
class Client:
    """HTTP access; a test replaces the opener, the origin and the pause."""

    opener: urllib.request.OpenerDirector = HTTPS_OPENER
    origin: str | None = None
    pause: Callable[[float], None] = time.sleep
    tokens: dict[str, str] = field(default_factory=dict)

    def url(self, address: str) -> str:
        """`address`, moved to the stand-in origin when a test set one."""
        if self.origin is None:
            return address
        parts = urllib.parse.urlsplit(address)
        return self.origin + address[len(f"{parts.scheme}://{parts.netloc}") :]


def _trim(token: str) -> str:
    """Drop sentence punctuation and the closing bracket of an autolink."""
    if not PLACEHOLDERS[3].search(token):
        token = token.rstrip(".;:…")
    if token.endswith("**"):  # the end of bold text; one star is the "every tag" form
        token = token[:-2]
    while token.endswith(">") and token.count(">") > token.count("<"):
        token = token[:-1]
    return token


def is_skipped(path: str, text: str) -> bool:
    """Whether `text` on `path` is a placeholder or a listed exception."""
    if any(form.search(text) for form in PLACEHOLDERS):
        return True
    image, _, tag = text.rpartition(":")
    return (image, tag) in LOCAL_BUILDS or (path, tag) in HISTORICAL


def pages(root: Path) -> Iterator[tuple[str, Path]]:
    """The scanned pages as (repository path, file)."""
    for file in [root / "README.md", *sorted((root / "docs").rglob("*.md"))]:
        path = file.relative_to(root).as_posix()
        if file.is_file() and not path.startswith(tuple(SKIPPED_PATHS)):
            yield path, file


def compose_images(root: Path) -> dict[str, list[str]]:
    """The image lines that use a variable, for each compose file (repository path)."""
    found: dict[str, list[str]] = {}
    for file in sorted((root / "deploy").rglob("*")):
        path = file.relative_to(root).as_posix()
        if not fnmatch.fnmatchcase(path, COMPOSE_FILES) or not file.is_file():
            continue
        images = dict.fromkeys(COMPOSE_IMAGE_RE.findall(file.read_text(encoding="utf-8")))
        found[path] = [image for image in images if "$" in image]
    return found


def names_compose_file(content: str, path: str) -> bool:
    """Whether a page names the compose file `path`, or the directory of a default name."""
    directory, _, name = path.rpartition("/")
    names = [path]
    if name in DEFAULT_COMPOSE_NAMES:
        names.append(directory)
    return any(re.search(rf"(?<![\w-]){re.escape(n)}(?![\w-]|[./]\w)", content) for n in names)


def assignments(lines: list[str]) -> list[Assignment]:
    """The values a page sets, in page order; a placeholder is kept as an empty value."""
    found: list[Assignment] = []
    values: dict[str, str] = {}
    for number, line in enumerate(lines, start=1):
        for match in ASSIGNMENT_RE.finditer(line):
            name = match[1] or match[2] or match[3]
            value = substitute(_trim(match[4]), values)
            if any(form.search(value) for form in PLACEHOLDERS):
                value = ""
            values[name] = value or values.get(name, "")
            found.append(Assignment(number, name, value))
    return found


def values_at(settings: list[Assignment], number: int, later: bool) -> dict[str, str]:
    """The value of each variable on line `number`; `later` adds those set only below it."""
    unusable = {s.name: "" for s in settings}
    real = [s for s in settings if s.value]
    below = {s.name: s.value for s in reversed(real) if later and s.line > number}
    return unusable | below | {s.name: s.value for s in real if s.line <= number}


def substitute(text: str, values: Mapping[str, str], reads: set[str] | None = None) -> str:
    """`text` with every variable that has a value or a default replaced.

    `reads` collects the names that were looked up; a default that is not used is not read.
    """

    def value_of(match: re.Match[str]) -> str:
        if reads is not None:
            reads.add(match[1] or match[2])
        default = match[3] if DEFAULT_RE.match(match[0]) else ""
        # An empty value is a placeholder the reader fills in: a shell then takes that value
        # and not the default, so the reference stays unresolved.
        return values.get(match[1] or match[2], default) or match[0]

    for _level in range(MAX_NESTING):
        text = VARIABLE_RE.sub(value_of, text)
    return text


def run_ends(settings: list[Assignment]) -> dict[int, int]:
    """The last line of the run of neighbouring assignment lines, for each such line."""
    ends: dict[int, int] = {}
    for line in sorted({s.line for s in settings}, reverse=True):
        ends[line] = ends.get(line + 1, line)
    return ends


def compose_commands(lines: list[str], files: Iterable[str]) -> Iterator[tuple[int, list[str]]]:
    """The line of each compose command with its files: those it names, else those named last.

    A command that names no file and stands above every named file has an empty list.
    """
    named = list(files)
    last: list[str] = []
    start = 0
    for number, line in enumerate(lines, start=1):
        start = start or number
        if line.rstrip().endswith("\\") and number < len(lines):
            continue
        command = "\n".join(lines[start - 1 : number])
        last = [file for file in named if names_compose_file(command, file)] or last
        if COMPOSE_COMMAND_RE.search(command):
            yield number, last
        start = 0


def compose_references(
    lines: list[str], settings: list[Assignment], used: Mapping[str, list[str]]
) -> Iterator[tuple[int, str]]:
    """The compose images a page names, at the last assignment that sets one of their values.

    An image of a command that takes no value from the page is at the line of the command.

    A compose command takes its own files and the values set above it. Values that no
    compose command takes, as in an example `.env`, go to every compose file of the page.
    """
    ends = run_ends(settings)
    uses = [(number, files, False) for number, files in compose_commands(lines, used)]
    uses += [(end, list(used), True) for end in sorted(set(ends.values()))]
    taken: set[Assignment] = set()
    for number, files, left_over in uses:
        current = {s.name: s for s in settings if s.value and s.line <= number}
        if not files:
            # The files of this command are unknown, but the values above it are its own.
            taken |= set(current.values())
        # A value set below a command does not reach it, so its default counts there.
        known = settings if left_over else [s for s in settings if s.line <= number]
        values = values_at(known, number, later=False)
        for image in dict.fromkeys(i for file in files for i in used[file]):
            reads: set[str] = set()
            text = substitute(image, values, reads)
            own = {current[name] for name in reads if name in current}
            if left_over:
                own = {s for s in own - taken if ends[s.line] == number}
            else:
                taken |= own
            # A command also pulls an image that has only defaults.
            if own or not left_over:
                yield max((s.line for s in own), default=number), text


def release_marked(lines: list[str]) -> set[int]:
    """The numbers of the lines a release pull request rewrites."""
    marked: set[int] = set()
    in_block = False
    for number, line in enumerate(lines, start=1):
        in_block = in_block or f"{RELEASE_MARKER}-start" in line
        if in_block or RELEASE_MARKER in line:
            marked.add(number)
        in_block = in_block and f"{RELEASE_MARKER}-end" not in line
    return marked


def page_references(
    path: str, content: str, compose: Mapping[str, list[str]] | None = None
) -> Iterator[Reference]:
    """Every reference of one page, placeholders and exceptions included."""
    lines = [HTML_RE.sub(" ", line) for line in content.splitlines()]
    marked = release_marked(content.splitlines())
    settings = assignments(lines)
    texts = [
        (number, substitute(line, values_at(settings, number, later=True)))
        for number, line in enumerate(lines, start=1)
    ]
    filled = [text for _, text in texts]
    page = "\n".join([content, *filled])
    used = {f: images for f, images in (compose or {}).items() if names_compose_file(page, f)}
    texts += compose_references(filled, settings, used)
    for number, text in texts:
        for pattern in (IMAGE_RE, DOWNLOAD_RE):
            for match in pattern.finditer(text):
                yield Reference(path, number, _trim(match.group(0)), number in marked)


def collect(root: Path) -> list[Reference]:
    """The references that must resolve."""
    found: list[Reference] = []
    compose = compose_images(root)
    for path, file in pages(root):
        content = file.read_text(encoding="utf-8")
        found += [
            r for r in page_references(path, content, compose) if not is_skipped(path, r.text)
        ]
    return found


def _once(
    client: Client, url: str, method: str, headers: Mapping[str, str]
) -> tuple[int, str, bytes]:
    """One request: (status, Location header, body)."""
    request = urllib.request.Request(url, headers=dict(headers), method=method)  # noqa: S310
    try:
        with client.opener.open(request, timeout=TIMEOUT_S) as response:
            return response.status, "", response.read(MAX_TOKEN_BYTES)
    except urllib.error.HTTPError as error:
        with error:
            return error.code, error.headers.get("Location", ""), b""


def _retrying(
    client: Client, url: str, method: str, headers: Mapping[str, str], refusal: int | None = None
) -> tuple[int, str, bytes]:
    """`_once`, repeated for 408, 429, 5xx and connection errors only.

    `refusal` is one more status that stands for a server that refuses for now.

    The message never holds `url`: a redirect target may be a signed address.
    """
    problem = "no attempt made"
    for attempt in range(MAX_TRIES):
        if attempt:
            client.pause(PAUSES_S[attempt - 1])
        try:
            answer = _once(client, url, method, headers)
        except OSError as error:
            problem = str(error)
            continue
        except http.client.HTTPException as error:  # its text may quote the address
            problem = type(error).__name__
            continue
        if answer[0] not in (*RETRIED, refusal) and answer[0] < SERVER_ERRORS:
            return answer
        problem = f"HTTP {answer[0]}"
    raise Unreachable(f"{problem} after {MAX_TRIES} tries")


def fetch(client: Client, address: str, method: str, headers: Mapping[str, str]) -> bytes:
    """The body of a 200 answer, following redirects inside https."""
    url = client.url(address)
    allowed = f"{client.origin}/" if client.origin else "https://"
    # GitHub answers 403 to a client it throttles, never for a file that does not exist.
    refusal = FORBIDDEN if address.startswith("https://github.com/") else None
    for hop in range(MAX_REDIRECTS + 1):
        if not url.startswith(allowed):
            raise Missing("redirects to an address that is not https")
        try:
            status, location, body = _retrying(client, url, method, headers, refusal)
        except Unreachable as error:
            where = f"{address} (redirect {hop})" if hop else address
            raise Unreachable(f"{where}: {error}") from error
        if status == http.client.OK:
            return body
        if status not in REDIRECTS or not location:
            raise Missing(_reason(status))
        url = urllib.parse.urljoin(url, location)
        headers = {}  # a token is for the registry only, never for a redirect target
    raise Missing(f"more than {MAX_REDIRECTS} redirects")


def _reason(status: int) -> str:
    if status == NOT_FOUND:
        return "not found"
    if status in NOT_PUBLIC:
        return f"not found (HTTP {status}: not publicly readable)"
    return f"not found (HTTP {status})"


def _token(client: Client, registry: str, name: str) -> str:
    """An anonymous pull token for one repository, asked once."""
    key = f"{registry}/{name}"
    if key not in client.tokens:
        address = f"{REGISTRIES[registry][0]}&scope=repository:{name}:pull"
        try:
            client.tokens[key] = str(json.loads(fetch(client, address, "GET", {}))["token"])
        except (ValueError, KeyError, TypeError) as error:
            raise Unreachable(f"{registry}: unusable token answer for {name}") from error
    return client.tokens[key]


def resolve(client: Client, text: str) -> None:
    """Return when `text` exists; raise `Missing` or `Unreachable`."""
    if not text.isascii():
        raise Missing("contains a character that no image name or address can have")
    if text.startswith("http://"):
        raise Missing("is not an https address")
    if text.startswith("https://"):
        fetch(client, text, "HEAD", {})
        return
    registry, rest = text.split("/", 1)
    rest, _, digest = rest.partition("@")
    name, _, tag = rest.partition(":")
    if registry == "docker.io" and "/" not in name:
        name = f"library/{name}"
    headers = {"Authorization": f"Bearer {_token(client, registry, name)}"}
    headers["Accept"] = MANIFEST_TYPES
    address = f"{REGISTRIES[registry][1]}/v2/{name}/manifests/{digest or tag}"
    fetch(client, address, "HEAD", headers)


def check(client: Client, references: list[Reference]) -> list[str]:
    """One finding per occurrence that fails; each distinct text is asked once."""
    answers: dict[str, str] = {}
    findings: list[str] = []
    for ref in references:
        if ref.release_marked:
            findings.append(
                f"{ref.path}:{ref.line} {ref.text}: on a release-please line; the release "
                "pull request would name it before it is published"
            )
        if ref.text not in answers:
            try:
                resolve(client, ref.text)
                answers[ref.text] = ""
            except Missing as error:
                answers[ref.text] = str(error)
            except Unreachable as error:
                error.findings = tuple(findings)
                raise
        if answers[ref.text]:
            findings.append(f"{ref.path}:{ref.line} {ref.text}: {answers[ref.text]}")
    return findings


def main(argv: list[str] | None = None, client: Client | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--root", type=Path, default=ROOT, help="repository root")
    root = parser.parse_args(argv).root
    try:
        references = collect(root)
        if not references:
            print("documented downloads: no reference found, nothing checked", file=sys.stderr)
            return 2
        findings = check(client or Client(), references)
    except (OSError, UnicodeDecodeError) as error:
        print(f"documented downloads: cannot read a page: {error}", file=sys.stderr)
        return 2
    except Unreachable as error:
        for finding in error.findings:
            print(finding, file=sys.stderr)
        print(f"documented downloads: server unreachable, not checked: {error}", file=sys.stderr)
        return 2
    for finding in findings:
        print(finding, file=sys.stderr)
    if findings:
        return 1
    distinct = len({ref.text for ref in references})
    print(f"documented downloads: resolved {distinct} references ({len(references)} mentions)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
