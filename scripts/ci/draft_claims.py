#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Check numeric tokens in a forge-text draft against evidence files."""

from __future__ import annotations

import re
import sys
from pathlib import Path

TOKEN = re.compile(r"(?<![A-Za-z0-9.])\d[0-9A-Za-z]*(?:\.\d[0-9A-Za-z]*)*")
THOUSANDS = re.compile(r"(?<=\d),(?=\d{3}(?!\d))")
# A draft claim is a token outside identifiers: no underscore directly before or after
# it, so `cos_1deg_sq` and `sm_75` hold no claim. Possessive quantifiers keep a token
# from being cut short to pass the trailing check (`1.25_rc` is skipped whole, never
# read as `1.2`). Evidence keeps TOKEN, which still splits at underscores.
CLAIM = re.compile(r"(?<![A-Za-z0-9._])\d[0-9A-Za-z]*+(?:\.\d[0-9A-Za-z]*+)*+(?!_)")
# Strip Markdown link destinations that follow a single-line link label in unescaped
# square brackets with one level of nested bracket pairs, none directly followed by
# `(`: either a bare destination with no whitespace and up to three nested or
# backslash-escaped parenthesis pairs, or an angle-bracket destination `<...>` with
# backslash escapes and no unescaped `<`, `>`, or line breaks, each followed by an
# optional space-separated single-line title in double quotes, single quotes, or
# parentheses and optional trailing horizontal whitespace before `)`. Anything else
# stays checked. An opening bracket is escaped only after an odd number of backslashes.
LINK_TEXT = r"(?:\\\S|[^()\s\\])*+"
LINK_LEVEL_1 = rf"{LINK_TEXT}(?:\({LINK_TEXT}\){LINK_TEXT})*+"
LINK_LEVEL_2 = rf"{LINK_TEXT}(?:\({LINK_LEVEL_1}\){LINK_TEXT})*+"
LINK_LEVEL_3 = rf"{LINK_TEXT}(?:\({LINK_LEVEL_2}\){LINK_TEXT})*+"
LINK_DEST = rf"(?:<(?:\\[^\r\n]|[^<>\\\r\n])*+>|(?![<\s)]){LINK_LEVEL_3})"
LINK_TITLE = (
    r'(?:"(?:\\[^\r\n]|[^"\\\r\n])*+"'
    r"|'(?:\\[^\r\n]|[^'\\\r\n])*+'"
    r"|\((?:\\[^\r\n]|[^()\\\r\n])*+\))"
)
LINK_LABEL_TEXT = r"(?:\\[^\r\n]|[^\[\]\\\r\n])*+"
LINK_LABEL = rf"\[{LINK_LABEL_TEXT}(?:\[{LINK_LABEL_TEXT}\](?!\(){LINK_LABEL_TEXT})*+\]"
LINK = re.compile(
    rf"(?<!\\)(?P<escapes>(?:\\\\)*+)(?P<label>{LINK_LABEL})"
    rf"\({LINK_DEST}(?: ++{LINK_TITLE})?[ \t]*+\)"
)
MAX_BYTES = 1024 * 1024
MIN_ARGS = 3


def strip_link_destinations(text: str) -> str:
    """Drop the destination of each inline link and keep its label."""
    return LINK.sub(lambda match: match.group("escapes") + match.group("label"), text)


def distinct_tokens(pattern: re.Pattern[str], text: str) -> list[str]:
    """Return distinct multi-character matches of pattern in their first-seen order."""
    normalized = THOUSANDS.sub("", strip_link_destinations(text))
    return list(dict.fromkeys(token for token in pattern.findall(normalized) if len(token) > 1))


def tokens(text: str) -> list[str]:
    """Return distinct numeric tokens in their first-seen order."""
    return distinct_tokens(TOKEN, text)


def claim_tokens(text: str) -> list[str]:
    """Return the distinct numeric tokens of a draft that are not part of an identifier."""
    return distinct_tokens(CLAIM, text)


def read_input(path: Path) -> str:
    """Read at most one MiB of UTF-8 text, refusing larger inputs."""
    with path.open("rb") as stream:
        data = stream.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ValueError(f"file exceeds {MAX_BYTES} bytes")
    return data.decode("utf-8")


def main(argv: list[str]) -> int:
    if len(argv) < MIN_ARGS:
        print(
            "usage: draft_claims.py <draft.md> <evidence.md> [<evidence.md> ...]", file=sys.stderr
        )
        return 2
    contents: list[str] = []
    for name in argv[1:]:
        try:
            contents.append(read_input(Path(name)))
        except (OSError, UnicodeError, ValueError) as error:
            print(f"{name}: {error}", file=sys.stderr)
            return 2
    draft = claim_tokens(contents[0])
    have = {token for content in contents[1:] for token in tokens(content)}
    missing = [token for token in draft if token not in have]
    for token in missing:
        print(f"missing in evidence: {token}")
    print(f"draft tokens {len(draft)}, missing {len(missing)}")
    return 1 if missing else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
