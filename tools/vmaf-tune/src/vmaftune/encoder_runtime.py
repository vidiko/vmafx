# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Encoder runtime-token parsing for ``vmaf-tune compare``.

Codec adapters describe the FFmpeg argv shape (``libsvtav1`` uses
``-c:v libsvtav1``). Runtime variants describe which FFmpeg binary backs
that adapter in one compare run. This keeps forks such as SVT-AV1-HDR
auditable without pretending they are a distinct FFmpeg encoder.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Iterable, Sequence


@dataclasses.dataclass(frozen=True)
class EncoderRuntimeSpec:
    """Resolved encoder token used by compare/report rows.

    ``token`` is the user-facing label (for example
    ``libsvtav1@svt-av1-hdr``). ``adapter`` is the adapter-registry key
    used for argv construction (``libsvtav1``). ``ffmpeg_bin`` is the
    runtime bound to that one token.
    """

    token: str
    adapter: str
    variant: str
    ffmpeg_bin: str
    codec_args: tuple[str, ...] = ()


# Tuning-profile variants that change the codec argv rather than the FFmpeg
# binary. ``libx264@grain`` and ``libx265@grain`` are both ``-tune grain``;
# later texture/psy variants extend this table when they land.
_TUNING_PROFILE_ARGS: dict[tuple[str, str], tuple[str, ...]] = {
    ("libx264", "grain"): ("-tune", "grain"),
    ("libx265", "grain"): ("-tune", "grain"),
}


def _variant_codec_args(adapter: str, variant: str) -> tuple[str, ...]:
    """Resolve the extra FFmpeg argv a registry variant contributes.

    A plain ``ADAPTER`` has no variant args. A variant of an unknown adapter
    stays a display label so ``--predicate-module`` can use custom codec
    names. A variant of a known adapter must exist in the registry and be
    ``implemented``; tuning profiles also need an argv mapping here, so a
    typo or a still-planned profile fails before any encode starts.
    """
    if not variant:
        return ()
    from .codec_adapters import registry

    try:
        row = registry.variant(adapter, variant)
    except KeyError:
        try:
            registry.row(adapter)
        except KeyError:
            return ()
        raise ValueError(f"unknown encoder variant {adapter}@{variant}") from None
    if row["status"] != registry.StatusImplemented:
        raise ValueError(f"encoder variant {adapter}@{variant} is {row['status']}, not implemented")
    if row["kind"] == "runtime-fork":
        return ()
    if row["kind"] != "tuning-profile":
        raise ValueError(
            f"encoder variant {adapter}@{variant} has unsupported kind {row['kind']!r}"
        )
    try:
        return _TUNING_PROFILE_ARGS[(adapter, variant)]
    except KeyError:
        raise ValueError(f"encoder variant {adapter}@{variant} has no codec-argv mapping") from None


def parse_encoder_runtime_token(token: str, *, ffmpeg_bin: str = "ffmpeg") -> EncoderRuntimeSpec:
    """Parse ``ADAPTER`` or ``ADAPTER@VARIANT`` into a runtime spec.

    The variant suffix selects the registry row that describes it. Runtime
    forks (``libsvtav1@svt-av1-hdr``) keep the base adapter key and only bind
    a token-local FFmpeg binary; tuning profiles such as ``libx264@grain``
    also contribute codec argv through ``codec_args``.
    """
    raw = token.strip()
    if not raw:
        raise ValueError("empty encoder token")
    if raw.count("@") > 1:
        raise ValueError(f"invalid encoder token {token!r}: use ADAPTER or ADAPTER@VARIANT")

    if "@" in raw:
        adapter, variant = raw.split("@", 1)
        if not adapter or not variant:
            raise ValueError(f"invalid encoder token {token!r}: adapter and variant are required")
    else:
        adapter = raw
        variant = ""

    for part_name, part in (("adapter", adapter), ("variant", variant)):
        if not part:
            continue
        if any(ch.isspace() for ch in part):
            raise ValueError(f"invalid encoder token {token!r}: {part_name} contains whitespace")
        if "," in part or "=" in part:
            raise ValueError(f"invalid encoder token {token!r}: {part_name} contains ',' or '='")

    display = f"{adapter}@{variant}" if variant else adapter
    return EncoderRuntimeSpec(
        token=display,
        adapter=adapter,
        variant=variant,
        ffmpeg_bin=ffmpeg_bin,
        codec_args=_variant_codec_args(adapter, variant),
    )


def resolve_encoder_runtime_specs(
    tokens: Sequence[str],
    *,
    ffmpeg_bin: str = "ffmpeg",
    encoder_ffmpeg_bins: Iterable[str] | None = None,
) -> tuple[EncoderRuntimeSpec, ...]:
    """Resolve compare encoder tokens and per-token FFmpeg bindings.

    ``encoder_ffmpeg_bins`` entries use ``TOKEN=PATH`` where ``TOKEN`` is
    an exact member of ``tokens`` after normalisation. Unknown binding
    keys are rejected so a typo cannot silently route a variant through
    the global FFmpeg binary.
    """
    specs = tuple(parse_encoder_runtime_token(token, ffmpeg_bin=ffmpeg_bin) for token in tokens)
    seen: set[str] = set()
    duplicates: list[str] = []
    for spec in specs:
        if spec.token in seen:
            duplicates.append(spec.token)
        else:
            seen.add(spec.token)
    if duplicates:
        raise ValueError(f"duplicate encoder token(s): {', '.join(duplicates)}")

    by_token = {spec.token: spec for spec in specs}
    overrides: dict[str, str] = {}
    for raw_binding in encoder_ffmpeg_bins or ():
        binding = raw_binding.strip()
        if "=" not in binding:
            raise ValueError(f"invalid --encoder-ffmpeg-bin {raw_binding!r}: expected ENCODER=PATH")
        raw_key, raw_path = binding.split("=", 1)
        key = parse_encoder_runtime_token(raw_key).token
        path = raw_path.strip()
        if not path:
            raise ValueError(
                f"invalid --encoder-ffmpeg-bin {raw_binding!r}: PATH must not be empty"
            )
        if key not in by_token:
            known = ", ".join(sorted(by_token))
            raise ValueError(
                f"invalid --encoder-ffmpeg-bin {raw_binding!r}: {key!r} is not in "
                f"--encoders ({known})"
            )
        overrides[key] = path

    return tuple(
        dataclasses.replace(spec, ffmpeg_bin=overrides.get(spec.token, spec.ffmpeg_bin))
        for spec in specs
    )


def reject_unbound_runtime_fork(spec: EncoderRuntimeSpec, *, command: str) -> None:
    """Reject a runtime-fork token in a command with no per-token FFmpeg binding.

    ``compare`` binds ``ADAPTER@VARIANT`` to one FFmpeg binary via
    ``--encoder-ffmpeg-bin``. Commands that only carry one global
    ``--ffmpeg-bin`` cannot honour that binding; silently running the base
    adapter would mislabel the output as the fork. Tuning-profile variants
    carry argv and are accepted.
    """
    if not spec.variant or spec.codec_args:
        return
    from .codec_adapters import registry

    try:
        row = registry.variant(spec.adapter, spec.variant)
    except KeyError:
        return
    if row["kind"] == "runtime-fork":
        raise ValueError(
            f"{command}: encoder token {spec.token!r} selects a runtime-fork variant, "
            "but this command has no per-token --encoder-ffmpeg-bin binding; "
            "use compare with --encoder-ffmpeg-bin or pass the base adapter"
        )


__all__ = [
    "EncoderRuntimeSpec",
    "parse_encoder_runtime_token",
    "reject_unbound_runtime_fork",
    "resolve_encoder_runtime_specs",
]
