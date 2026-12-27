// Copyright 2026 Lusoris
// SPDX-License-Identifier: EUPL-1.2

package encoder

import (
	"context"
	"strings"
	"testing"

	"github.com/VMAFx/vmafx/pkg/corpus"
)

func TestGrainVariantsEmitTuneGrain(t *testing.T) {
	t.Parallel()
	for _, tc := range []struct {
		token string
		codec string
	}{
		{"libx264@grain", "libx264"},
		{"libx265@grain", "libx265"},
	} {
		t.Run(tc.token, func(t *testing.T) {
			t.Parallel()
			enc, err := New(tc.token)
			if err != nil {
				t.Fatalf("New(%q): %v", tc.token, err)
			}
			if enc.Name() != tc.codec {
				t.Errorf("Name() = %q, want base codec %q", enc.Name(), tc.codec)
			}
			var argv []string
			_, err = enc.Encode("in.mkv", EncodeParams{
				CRF:        28,
				OutputPath: t.TempDir() + "/out.mkv",
				FFmpegBin:  "missing-ffmpeg",
				Runner: func(_ context.Context, got []string) corpus.RunResult {
					argv = append(argv, got...)
					return corpus.RunResult{}
				},
			})
			if err != nil {
				t.Fatalf("Encode: %v", err)
			}
			want := "-c:v " + tc.codec + " -crf 28 -tune grain"
			if got := strings.Join(argv, " "); !strings.Contains(got, want) {
				t.Fatalf("argv = %q, want substring %q", got, want)
			}
		})
	}
}

func TestPlainEncodersDoNotEmitTuneGrain(t *testing.T) {
	t.Parallel()
	for _, codec := range KnownEncoders() {
		enc, err := New(codec)
		if err != nil {
			t.Fatalf("New(%q): %v", codec, err)
		}
		var argv []string
		_, err = enc.Encode("in.mkv", EncodeParams{
			CRF:        28,
			OutputPath: t.TempDir() + "/out.mkv",
			Runner: func(_ context.Context, got []string) corpus.RunResult {
				argv = append(argv, got...)
				return corpus.RunResult{}
			},
		})
		if err != nil {
			t.Fatalf("Encode(%q): %v", codec, err)
		}
		if strings.Contains(strings.Join(argv, " "), "-tune grain") {
			t.Errorf("%s unexpectedly emits -tune grain: %v", codec, argv)
		}
	}
}

func TestVariantRejectsUnknownPlannedAndUnsupported(t *testing.T) {
	t.Parallel()
	for _, token := range []string{
		"libx264@psy-rd",        // registry row exists but is still planned
		"libx264@nope",          // no registry row
		"libsvtav1@svt-av1-hdr", // runtime fork; Stage-1 has no libsvtav1
	} {
		if _, err := New(token); err == nil {
			t.Errorf("New(%q) succeeded, want error", token)
		}
	}
}

func TestVariantRejectsMalformedTokens(t *testing.T) {
	t.Parallel()
	for _, token := range []string{
		"",
		"@",
		"libx264@",
		"@grain",
		"libx264@grain@extra",
	} {
		if _, err := New(token); err == nil {
			t.Errorf("New(%q) succeeded, want malformed-token error", token)
		}
	}
}
