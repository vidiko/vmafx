#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Positive, negative and boundary cases for check_documented_downloads.py.

Every server is the loopback stand-in of ``scripts/lib/http_stand_in.py``; no
test uses the network.
"""

import contextlib
import fnmatch
import io
import json
import re
import sys
import tempfile
import unittest
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from scripts.docs import check_documented_downloads as check  # noqa: E402
from scripts.lib.http_stand_in import StandIn  # noqa: E402

APP = "ghcr.io/o/app"
AUTH_PATH = "/token?service=ghcr.io&scope=repository:o/app:pull"
AUTH_BODY = b'{"token": "anonymous"}'
LIVE = "/v2/o/app/manifests/v1"
ASSET = "/o/r/releases/download/v1/tool.tar.gz"
DOWNLOAD = f"https://github.com{ASSET}"


def http_opener() -> urllib.request.OpenerDirector:
    """Like the https-only opener of the check, for the loopback stand-in."""
    opener = urllib.request.OpenerDirector()
    for handler in (
        urllib.request.HTTPHandler(),
        urllib.request.HTTPDefaultErrorHandler(),
        urllib.request.HTTPErrorProcessor(),
    ):
        opener.add_handler(handler)
    return opener


class Tree(unittest.TestCase):
    def setUp(self) -> None:
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        (self.root / "docs/adr").mkdir(parents=True)
        self.pauses: list[float] = []

    def page(self, path: str, content: str) -> None:
        (self.root / path).write_text(content, encoding="utf-8")

    def run_check(self, server: StandIn) -> tuple[int, str, str]:
        client = check.Client(opener=http_opener(), origin=server.base, pause=self.pauses.append)
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            status = check.main(["--root", str(self.root)], client=client)
        return status, out.getvalue(), err.getvalue()


class ImageTests(Tree):
    def test_live_tag_passes(self) -> None:
        self.page("README.md", f"Run `{APP}:v1`.\nAgain: {APP}:v1\n")
        with StandIn(bodies={AUTH_PATH: AUTH_BODY, LIVE: b""}, unlisted_status=404) as server:
            status, out, _ = self.run_check(server)
        self.assertEqual(status, 0)
        self.assertIn("resolved 1 references (2 mentions)", out)
        self.assertEqual(server.requests, [AUTH_PATH, LIVE])

    def test_dead_tag_fails_and_names_file_and_line(self) -> None:
        self.page("docs/guide.md", f"# Guide\n\ndocker run {APP}:v2 \\\n")
        with StandIn(bodies={AUTH_PATH: AUTH_BODY, LIVE: b""}, unlisted_status=404) as server:
            status, _, err = self.run_check(server)
        self.assertEqual(status, 1)
        self.assertIn(f"docs/guide.md:3 {APP}:v2: not found", err)
        self.assertEqual(self.pauses, [], "404 is not retried")

    def test_digest_is_looked_up_by_digest(self) -> None:
        digest = "sha256:" + "a" * 64
        self.page("README.md", f"{APP}@{digest}\n")
        path = f"/v2/o/app/manifests/{digest}"
        with StandIn(bodies={AUTH_PATH: AUTH_BODY, path: b""}, unlisted_status=404) as server:
            self.assertEqual(self.run_check(server)[0], 0)

    def test_refused_token_is_a_finding_not_a_pass(self) -> None:
        self.page("README.md", f"{APP}:v1\n")
        with StandIn(unlisted_status=403) as server:
            status, _, err = self.run_check(server)
        self.assertEqual(status, 1)
        self.assertIn("not publicly readable", err)

    def test_token_answer_without_a_token_is_not_a_pass(self) -> None:
        self.page("README.md", f"{APP}:v1\n")
        with StandIn(body=json.dumps({}).encode()) as server:
            self.assertEqual(self.run_check(server)[0], 2)


OWNER = "ghcr.io/o"
COMPOSE = """services:
  app:
    image: ${IMAGE_REGISTRY:-local}/app:${APP_TAG:-dev}
  other:
    image: prom/prometheus:v3
"""
UP = "docker compose -f deploy/stack/compose.yaml up"


class VariableTests(Tree):
    def setUp(self) -> None:
        super().setUp()
        (self.root / "deploy/stack").mkdir(parents=True)
        self.page("deploy/stack/compose.yaml", COMPOSE)

    def test_live_tag_in_a_variable_passes(self) -> None:
        self.page("docs/guide.md", f"IMAGE_REGISTRY=ghcr.io/o APP_TAG=v1 \\\n  {UP}\n")
        with StandIn(bodies={AUTH_PATH: AUTH_BODY, LIVE: b""}, unlisted_status=404) as server:
            status, out, _ = self.run_check(server)
        self.assertEqual((status, server.requests), (0, [AUTH_PATH, LIVE]))
        self.assertIn("(1 mentions)", out)

    def test_dead_tag_in_a_variable_fails(self) -> None:
        for page in (
            f"x\nIMAGE_REGISTRY=ghcr.io/o APP_TAG=v2 {UP}\n",
            f"export IMAGE_REGISTRY=ghcr.io/o\nexport APP_TAG='v2'\n{UP}\n",
        ):
            with self.subTest(page=page):
                self.page("docs/guide.md", page)
                with StandIn(bodies={AUTH_PATH: AUTH_BODY, LIVE: b""}, unlisted_status=404) as s:
                    status, _, err = self.run_check(s)
                self.assertEqual(status, 1)
                self.assertIn(f"docs/guide.md:2 {APP}:v2: not found", err)

    def test_local_registry_and_placeholder_tag_are_not_looked_up(self) -> None:
        images = check.compose_images(self.root)
        local = f"IMAGE_REGISTRY=local APP_TAG=dev {UP}\n"
        self.assertEqual(list(check.page_references("docs/a.md", local, images)), [])
        self.page("docs/guide.md", f"IMAGE_REGISTRY=ghcr.io/o APP_TAG=<tag> {UP}\n")
        self.assertEqual(check.collect(self.root), [])

    def texts(self, content: str) -> list[str]:
        """The references of one page that would be looked up."""
        self.page("docs/guide.md", content)
        return [ref.text for ref in check.collect(self.root)]

    def test_every_way_to_set_a_page_variable_is_followed(self) -> None:
        for setting in (
            "tag=v9.9.9",
            "TAG='v9.9.9'",
            "export tag=v9.9.9",
            "$tag = 'v9.9.9'",
            '$env:TAG = "v9.9.9"',
            "set -x tag v9.9.9",
            "set -gx TAG v9.9.9",
            "  TAG: v9.9.9",
            "version=v9.9.9\ntag=$version",
        ):
            name = "TAG" if "TAG" in setting else "tag"
            for use in (f"${name}", f"${{{name}}}", f"${{{name}:-v1}}"):
                with self.subTest(setting=setting, use=use):
                    found = self.texts(f"{setting}\n\ndocker pull {APP}:{use}-cuda13\n")
                    self.assertEqual(found, [f"{APP}:v9.9.9-cuda13"])

    def test_dead_tag_behind_a_page_variable_fails_where_it_is_used(self) -> None:
        self.page("docs/guide.md", f"tag=v2\n\ndocker pull {APP}:$tag\n")
        with StandIn(bodies={AUTH_PATH: AUTH_BODY, LIVE: b""}, unlisted_status=404) as server:
            status, _, err = self.run_check(server)
        self.assertEqual(status, 1)
        self.assertIn(f"docs/guide.md:3 {APP}:v2: not found", err)

    def test_a_placeholder_value_does_not_hide_the_real_one(self) -> None:
        pull = f"docker pull {APP}:$tag\n"
        self.assertEqual(self.texts(f"tag=v1\ntag=vX.Y.Z\n{pull}"), [f"{APP}:v1"])
        self.assertEqual(self.texts(f"{pull}tag=v1\n"), [f"{APP}:v1"])
        self.assertEqual(self.texts(f"tag=v1\n{pull}tag=v2\n{pull}"), [f"{APP}:v1", f"{APP}:v2"])

    def test_a_variable_without_a_usable_value_stays_a_placeholder(self) -> None:
        for setting in (
            "",
            "tag=<tag>",
            "tag=vX.Y.Z",
            "tag=$(git describe)",
            "tag=$tag",
            "--tag=v2",
        ):
            with self.subTest(setting=setting):
                self.assertEqual(self.texts(f"{setting}\ndocker pull {APP}:$tag\n"), [])

    def test_a_variable_may_hold_the_whole_name_or_part_of_an_address(self) -> None:
        self.assertEqual(self.texts(f"image={APP}\ndocker pull $image:v2\n"), [f"{APP}:v2"])
        address = "https://github.com/o/r/releases/download/v${V}/a-${V}.zip"
        self.assertEqual(self.texts(f"V=3\ncurl {address}\n"), [address.replace("${V}", "3")])

    def test_a_compose_image_line_of_another_form_is_read_too(self) -> None:
        self.page(
            "deploy/stack/compose.yaml", "    image: $IMAGE_REGISTRY/app:${APP_TAG:?set it}\n"
        )
        self.assertEqual(self.texts(f"IMAGE_REGISTRY=ghcr.io/o\nAPP_TAG=v2\n{UP}\n"), [f"{APP}:v2"])

    def test_a_default_that_names_another_variable_keeps_its_braces(self) -> None:
        image = f"{APP}:${{A:-${{B:-${{C:-v3}}}}}}"
        self.page("deploy/stack/compose.yaml", f"    image: {image}\n")
        for setting, tag in (("A=v1", "v1"), ("B=v2", "v2"), ("C=v4", "v4")):
            with self.subTest(setting=setting):
                self.assertEqual(self.texts(f"{setting}\n{UP}\n"), [f"{APP}:{tag}"])
        self.assertEqual(self.texts(f"docker pull {image}\n"), [f"{APP}:v3"])
        self.assertEqual(self.texts(f"docker pull {APP}:${{A:-${{B}}}}\n"), [])

    def test_a_value_the_reader_fills_in_keeps_the_default_out(self) -> None:
        """With `A=<tag>` a shell takes the reader's value, so no default is ever pulled."""
        pull = f"docker pull {APP}:${{A:-${{B:-v3}}}}\n"
        self.assertEqual(self.texts(f"A=<tag>\nB=v2\n{pull}"), [])
        self.assertEqual(self.texts(f"B=v2\n{pull}"), [f"{APP}:v2"])
        self.assertEqual(self.texts(f"A=v1\nA=<tag>\n{pull}"), [f"{APP}:v1"])

    def test_a_page_is_paired_only_with_the_compose_files_it_names(self) -> None:
        (self.root / "deploy/two").mkdir()
        self.page("deploy/two/compose.yaml", "    image: ghcr.io/o/two:${APP_TAG}\n")
        self.page("deploy/two/compose.gpu.yaml", "    image: ghcr.io/o/gpu:${APP_TAG}\n")
        setting = "IMAGE_REGISTRY=ghcr.io/o\nAPP_TAG=v1\n"
        two, gpu = (f"ghcr.io/o/{name}:v1" for name in ("two", "gpu"))
        for command, found in (
            (UP, [f"{APP}:v1"]),
            ("docker compose -f deploy/two/compose.yaml up", [two]),
            ("docker compose -f deploy/two/compose.gpu.yaml up", [gpu]),
            ("cd deploy/two && docker compose up", [two]),
            ("see [the stack](../deploy/two/).", [two]),
            ("cat deploy/two/README.md deploy/two-more", []),
            ("docker compose up", []),
        ):
            with self.subTest(command=command):
                self.assertEqual(self.texts(f"{setting}{command}\n"), found)

    def test_a_default_compose_file_directly_under_deploy_is_found(self) -> None:
        for name in ("compose.yaml", "docker-compose.yml"):
            with self.subTest(name=name):
                self.page(f"deploy/{name}", "    image: ghcr.io/o/top:${APP_TAG}\n")
                found = self.texts("APP_TAG=v2\ncd deploy && docker compose up\n")
                self.assertEqual(found, [f"{OWNER}/top:v2"])
                self.assertEqual(self.texts("APP_TAG=v2\ncd deploy-old && docker compose up\n"), [])
                (self.root / f"deploy/{name}").unlink()

    def test_a_variable_in_the_path_of_a_compose_file_is_replaced_first(self) -> None:
        self.page("deploy/stack/compose.gpu.yaml", "    image: ghcr.io/o/gpu:${APP_TAG}\n")
        command = "docker compose -f deploy/stack/compose.${FLAVOUR}.yaml up\n"
        self.assertEqual(self.texts(f"FLAVOUR=gpu\nAPP_TAG=v2\n{command}"), [f"{OWNER}/gpu:v2"])
        self.assertEqual(self.texts(f"FLAVOUR=cpu\nAPP_TAG=v2\n{command}"), [])

    def test_each_compose_command_takes_its_own_files_and_values(self) -> None:
        (self.root / "deploy/two").mkdir()
        for name in ("stack", "two"):
            self.page(f"deploy/{name}/compose.yaml", f"    image: ghcr.io/o/{name}:${{APP_TAG}}\n")
        one, two = (
            "docker compose -f deploy/{}/compose.yaml up".format(n) for n in ("stack", "two")
        )
        own = [f"{OWNER}/stack:v1", f"{OWNER}/two:v2"]
        for page, found in (
            (f"APP_TAG=v1\n{one}\nAPP_TAG=v2\n{two}\n", own),
            (f"APP_TAG=v1 {one}\nAPP_TAG=v2 {two}\n", own),
            (f"APP_TAG=v1 \\\n  {one}\n\nAPP_TAG=v2 \\\n  {two}\n", own),
            (
                "cd deploy/stack\nAPP_TAG=v1 docker compose up\n"
                "cd deploy/two\nAPP_TAG=v2 docker compose up\n",
                own,
            ),
            (f"APP_TAG=v1\n{one}\n{two}\n", [f"{OWNER}/stack:v1", f"{OWNER}/two:v1"]),
            # No command takes the value of an example file, so every named stack gets it.
            (f"{one}\n{two}\n\nAPP_TAG=v3\n", [f"{OWNER}/stack:v3", f"{OWNER}/two:v3"]),
        ):
            with self.subTest(page=page):
                self.assertEqual(self.texts(page), found)

    def two_stacks(self) -> tuple[str, str]:
        """Compose files that use `${A}` and `${B}`, and the command of each."""
        for name, variable in (("one", "A"), ("two", "B")):
            (self.root / f"deploy/{name}").mkdir()
            image = f"    image: ghcr.io/o/{name}:${{{variable}}}\n"
            self.page(f"deploy/{name}/compose.yaml", image)
        one, two = (f"docker compose -f deploy/{name}/compose.yaml up" for name in ("one", "two"))
        return one, two

    def test_a_bare_compose_command_does_not_take_a_file_named_below_it(self) -> None:
        _, two = self.two_stacks()
        bare = "docker compose up"
        for page, found in (
            (f"B=v2\n{bare}\nB=v1\n{two}\n", [f"{OWNER}/two:v1"]),
            (f"B=v1\n{two}\nB=v2\n{bare}\n", [f"{OWNER}/two:v1", f"{OWNER}/two:v2"]),
        ):
            with self.subTest(page=page):
                self.assertEqual(self.texts(page), found)

    def test_a_value_no_command_takes_is_kept_beside_one_that_is_taken(self) -> None:
        one, _ = self.two_stacks()
        page = f"deploy/two/compose.yaml\n\nA=v1\nB=v2\n{one}\n"
        self.assertEqual(self.texts(page), [f"{OWNER}/one:v1", f"{OWNER}/two:v2"])

    def test_a_compose_image_is_reported_where_its_own_value_is_set(self) -> None:
        one, two = self.two_stacks()
        self.page("docs/guide.md", f"A=v1 {one}\nB=v2 {two}\n")
        found = [(ref.line, ref.text) for ref in check.collect(self.root)]
        self.assertEqual(found, [(1, f"{OWNER}/one:v1"), (2, f"{OWNER}/two:v2")])

    def test_a_default_that_is_not_used_takes_no_value(self) -> None:
        one, _ = self.two_stacks()
        self.page("deploy/one/compose.yaml", "    image: ghcr.io/o/one:${A:-${B}}\n")
        self.page("docs/guide.md", f"deploy/two/compose.yaml\n\nA=v1\nB=v2\n{one}\n")
        found = [(ref.line, ref.text) for ref in check.collect(self.root)]
        self.assertEqual(found, [(3, f"{OWNER}/one:v1"), (4, f"{OWNER}/two:v2")])

    def test_an_image_with_only_a_default_is_read_at_its_command(self) -> None:
        one, _ = self.two_stacks()
        images = "    image: ghcr.io/o/one:${A}\n    image: ghcr.io/o/more:${C:-old}\n"
        self.page("deploy/one/compose.yaml", images)
        for page, found in (
            (f"text\n{one}\n", [(2, f"{OWNER}/more:old")]),
            (f"A=v1\n{one}\n", [(1, f"{OWNER}/one:v1"), (2, f"{OWNER}/more:old")]),
            # A value set below the command does not reach it.
            (f"{one}\nC=new {one}\n", [(1, f"{OWNER}/more:old"), (2, f"{OWNER}/more:new")]),
            (f"{one}\nC=<tag>\n", [(1, f"{OWNER}/more:old")]),
            # The reader fills in the value, so the default is not what is pulled.
            (f"C=<tag>\n{one}\n", []),
        ):
            with self.subTest(page=page):
                self.page("docs/guide.md", page)
                refs = [ref for ref in check.collect(self.root) if "$" not in ref.text]
                self.assertEqual([(ref.line, ref.text) for ref in refs], found)

    def test_an_image_in_a_block_scalar_is_read(self) -> None:
        for header in (">-", "|", "|2-", ">-  # folded", ""):
            with self.subTest(header=header):
                self.page(
                    "deploy/stack/compose.yaml",
                    f"  app:\n    image: {header}\n      {APP}:${{APP_TAG:-dev}}\n    ports: []\n",
                )
                self.assertEqual(self.texts(f"APP_TAG=v2\n{UP}\n"), [f"{APP}:v2"])


class DownloadTests(Tree):
    def setUp(self) -> None:
        super().setUp()
        self.page("README.md", f"curl -LO {DOWNLOAD}\n")

    def test_dead_asset_fails(self) -> None:
        with StandIn(unlisted_status=404) as server:
            status, _, err = self.run_check(server)
        self.assertEqual(status, 1)
        self.assertIn(f"README.md:1 {DOWNLOAD}: not found", err)

    def test_two_503_then_200_passes(self) -> None:
        with StandIn([503, 503]) as server:
            self.assertEqual(self.run_check(server)[0], 0)
        self.assertEqual(server.requests, [ASSET] * 3)
        self.assertEqual(self.pauses, list(check.PAUSES_S))

    def test_429_is_retried(self) -> None:
        with StandIn([429]) as server:
            self.assertEqual(self.run_check(server)[0], 0)

    def test_403_of_github_is_an_outage_not_a_missing_file(self) -> None:
        with StandIn(unlisted_status=403) as server:
            status, _, err = self.run_check(server)
        self.assertEqual(status, 2)
        self.assertIn("HTTP 403", err)
        self.assertEqual(len(server.requests), check.MAX_TRIES)

    def test_a_403_of_github_that_clears_passes(self) -> None:
        with StandIn([403]) as server:
            self.assertEqual(self.run_check(server)[0], 0)
        self.assertEqual(self.pauses, list(check.PAUSES_S[:1]))

    def test_an_address_without_https_fails(self) -> None:
        self.page("README.md", DOWNLOAD.replace("https:", "http:") + "\n")
        with StandIn() as server:
            status, _, err = self.run_check(server)
        self.assertEqual((status, server.requests), (1, []))
        self.assertIn("README.md:1", err)

    def test_persistent_503_is_unreachable(self) -> None:
        with StandIn([503] * 10) as server:
            status, out, err = self.run_check(server)
        self.assertEqual((status, out), (2, ""))
        self.assertIn("server unreachable", err)
        self.assertEqual(len(server.requests), check.MAX_TRIES)

    def test_an_outage_does_not_hide_an_earlier_finding(self) -> None:
        self.page("README.md", f"{APP}:v1 x-release-please-version\n")
        with StandIn(unlisted_status=503) as server:
            status, _, err = self.run_check(server)
        self.assertEqual(status, 2)
        self.assertIn(f"README.md:1 {APP}:v1: on a release-please line", err)

    def test_refused_connection_is_unreachable(self) -> None:
        with StandIn() as server:
            pass
        self.assertEqual(self.run_check(server)[0], 2)

    def test_redirect_is_followed(self) -> None:
        with StandIn() as server:
            server.redirects[ASSET] = "/storage/tool"
            self.assertEqual(self.run_check(server)[0], 0)
        self.assertEqual(server.requests, [ASSET, "/storage/tool"])

    def test_an_unreachable_redirect_target_is_not_printed(self) -> None:
        # a control character makes http.client quote the address in its own error
        for target in ("/storage/tool?sig=s3cret", "/storage/to\x7fol?sig=s3cret"):
            with self.subTest(target=target):
                with StandIn(redirects={ASSET: target}, unlisted_status=503) as server:
                    status, out, err = self.run_check(server)
                self.assertEqual(status, 2)
                self.assertIn(f"{DOWNLOAD} (redirect 1)", err)
                self.assertNotIn("s3cret", out + err)

    def test_redirect_to_another_scheme_is_refused(self) -> None:
        with StandIn(redirects={ASSET: "ftp://example.invalid/tool"}) as server:
            status, _, err = self.run_check(server)
        self.assertEqual(status, 1)
        self.assertIn("not https", err)

    def test_redirect_loop_is_bounded(self) -> None:
        with StandIn(redirects={ASSET: ASSET}) as server:
            status, _, err = self.run_check(server)
        self.assertEqual(status, 1)
        self.assertIn("redirects", err)
        self.assertEqual(len(server.requests), check.MAX_REDIRECTS + 1)


class CollectTests(Tree):
    def test_placeholders_are_skipped(self) -> None:
        self.page(
            "README.md",
            f"{APP}:<tag> {APP}:<release tag> {APP}:$tag-cuda\n"
            f"{APP}:vX.Y.Z-server {APP}@sha256:DIGEST {APP}:*\n"
            f"{APP}:... https://github.com/o/r/releases/download/<TAG>/a-<V>.zip\n"
            "https://github.com/o/r/releases/download/v${V}/a-${V}.tar.gz\n",
        )
        self.assertEqual(check.collect(self.root), [])

    def test_unlisted_odd_tags_are_not_skipped(self) -> None:
        odd = [
            f"{APP}:v9.9.9-not-real",
            f"{APP}:dev",
            f"{APP}:local",
            f"{APP}:DIGEST",
            f"{APP}-thing:e2e-test",
        ]
        self.page("README.md", " ".join(odd) + "\n")
        self.assertEqual([ref.text for ref in check.collect(self.root)], odd)

    def test_punctuation_is_not_part_of_a_reference(self) -> None:
        self.page("README.md", f"Pull {APP}:v1. See <{DOWNLOAD}>.\n")
        self.assertEqual([ref.text for ref in check.collect(self.root)], [f"{APP}:v1", DOWNLOAD])

    def test_html_and_an_ellipsis_do_not_hide_a_reference(self) -> None:
        for text in (f"{APP}:v9<br>", f"<code>{APP}:v9</code>", f"{APP}:v9...", f"{APP}:v9\u2026"):
            with self.subTest(text=text):
                self.page("README.md", f"{text}\n")
                self.assertEqual([r.text for r in check.collect(self.root)], [f"{APP}:v9"])
        self.page("README.md", f"{APP}@sha256:12ab... {APP}@sha256:12ab\u2026\n")
        self.assertEqual(check.collect(self.root), [])

    def test_bold_ends_a_reference_and_a_stuck_dash_is_a_finding(self) -> None:
        bold = check.page_references("docs/a.md", f"**{APP}:v1** and {APP}:*")
        self.assertEqual([r.text for r in bold], [f"{APP}:v1", f"{APP}:*"])
        self.page("README.md", f"{APP}:v1\u2014the image\n")
        with StandIn() as server:
            status, _, err = self.run_check(server)
        self.assertEqual(status, 1)
        self.assertIn("README.md:1", err)

    def test_record_pages_are_not_read(self) -> None:
        self.page("docs/adr/0001-a.md", f"{APP}:v1\n")
        self.page("docs/state.md", f"{APP}:v1\n")
        (self.root / "docs/state.d").mkdir()
        self.page("docs/state.d/pending.md", f"{APP}:v1\n")
        self.assertEqual(check.collect(self.root), [])

    def test_historical_name_is_allowed_on_its_page_only(self) -> None:
        path, tag = next(iter(check.HISTORICAL))
        self.assertTrue(check.is_skipped(path, f"{APP}:{tag}"))
        self.assertFalse(check.is_skipped("README.md", f"{APP}:{tag}"))
        self.assertFalse(check.is_skipped(path, f"{APP}:{tag}x"))

    def test_release_marked_reference_fails(self) -> None:
        self.page(
            "README.md",
            f"{APP}:v1 <!-- x-release-please-version -->\n"
            f"<!-- x-release-please-start-version -->\n{APP}:v1\n"
            f"<!-- x-release-please-end -->\n{APP}:v1\n",
        )
        with StandIn(bodies={AUTH_PATH: AUTH_BODY, LIVE: b""}) as server:
            status, _, err = self.run_check(server)
        self.assertEqual(status, 1)
        self.assertEqual(err.count("release-please line"), 2)
        self.assertNotIn("README.md:5", err)

    def test_no_reference_at_all_is_not_a_pass(self) -> None:
        self.page("README.md", "nothing here\n")
        with StandIn() as server:
            self.assertEqual(self.run_check(server)[0], 2)


class RepositoryTests(unittest.TestCase):
    """The real tree, without network access."""

    def test_the_tree_has_references_to_check(self) -> None:
        texts = [ref.text for ref in check.collect(ROOT)]
        self.assertTrue(any(text.startswith("ghcr.io/") for text in texts))
        self.assertTrue(any(text.startswith("https://github.com/") for text in texts))

    def test_the_compose_page_is_checked_through_its_variables(self) -> None:
        found = {r.text.split(":")[0] for r in check.collect(ROOT) if "compose.md" in r.path}
        names = ("server", "controller", "node")
        self.assertLessEqual({f"ghcr.io/vidiko/vmafx-{name}" for name in names}, found)

    def test_the_production_guide_is_checked_through_its_tag(self) -> None:
        found = {r.text for r in check.collect(ROOT) if "docker-production.md" in r.path}
        suffixes = {text.partition("-")[2] for text in found if text.startswith(check._OURS + ":")}
        self.assertLessEqual({"", "cuda13", "rocm10", "oneapi2026"}, suffixes)

    def test_every_listed_exception_is_still_documented(self) -> None:
        seen = {
            (path, ref.text)
            for path, file in check.pages(ROOT)
            for ref in check.page_references(path, file.read_text(encoding="utf-8"))
        }
        texts = {text for _, text in seen}
        self.assertEqual([k for k in check.LOCAL_BUILDS if ":".join(k) not in texts], [])
        tags = {(path, text.rpartition(":")[2]) for path, text in seen}
        self.assertEqual([k for k in check.HISTORICAL if k not in tags], [])

    def test_every_input_of_the_check_starts_the_docs_job(self) -> None:
        impact = json.loads((ROOT / ".github/ci-impact.json").read_text(encoding="utf-8"))
        patterns = impact["selectors"]["docs"]["patterns"]
        self.assertIn(check.COMPOSE_FILES, patterns)
        for path in (
            "deploy/stack/compose.yaml",
            "deploy/docker-compose.prod.yml",
            "deploy/compose/observability/compose.yaml",
            "scripts/docs/check_documented_downloads.py",
            "docs/a/b.md",
        ):
            with self.subTest(path=path):
                self.assertTrue(any(fnmatch.fnmatchcase(path, pattern) for pattern in patterns))

    def test_every_file_that_starts_the_job_is_read(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            for path in ("deploy/compose/a/other.yaml", "deploy/a/compose.yml", "deploy/a/b.yaml"):
                file = Path(folder, path)
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_text("image: $A\n", encoding="utf-8")
            read = check.compose_images(Path(folder))
        self.assertEqual(sorted(read), ["deploy/a/compose.yml", "deploy/compose/a/other.yaml"])

    def test_every_file_with_services_under_deploy_is_read(self) -> None:
        """A compose file with another name would be left out without a word."""
        files = {
            file.relative_to(ROOT).as_posix()
            for file in (ROOT / "deploy").rglob("*.y*ml")
            if re.search(r"^services:", file.read_text(encoding="utf-8"), re.M)
        }
        self.assertTrue(files)
        self.assertEqual(files - set(check.compose_images(ROOT)), set())

    def test_the_docs_workflow_runs_the_check(self) -> None:
        workflow = (ROOT / ".github/workflows/docs.yml").read_text(encoding="utf-8")
        self.assertIn("run: python3 scripts/docs/check_documented_downloads.py\n", workflow)


if __name__ == "__main__":
    unittest.main()
