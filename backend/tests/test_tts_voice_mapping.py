"""Tests for ``app.tts.voice_mapping`` (plan P-TTS3 / R4 Case A)."""

from __future__ import annotations

import pytest

from app.tts.voice_mapping import (
    AVAILABLE_VOICES,
    TONE_PRESETS,
    VOICE_MAP,
    resolve_tone,
    resolve_voice,
)

TEMPLATES = ["host_guest", "debate", "teacher_student", "casual_chat"]


@pytest.mark.parametrize("template", TEMPLATES)
def test_resolve_tone_returns_nonempty_for_each_template(template: str) -> None:
    assert isinstance(resolve_tone(template), str)
    assert resolve_tone(template).strip() != ""


def test_resolve_tone_unknown_template_raises() -> None:
    with pytest.raises(ValueError):
        resolve_tone("foo")


def test_tone_presets_cover_four_templates() -> None:
    assert set(TONE_PRESETS.keys()) == set(TEMPLATES)


@pytest.mark.parametrize("template", TEMPLATES)
def test_resolve_voice_returns_known_voice(template: str) -> None:
    for speaker, voice in VOICE_MAP[template].items():
        resolved = resolve_voice(speaker, template)
        assert resolved == voice
        assert resolved in AVAILABLE_VOICES


@pytest.mark.parametrize("template", TEMPLATES)
def test_case_a_speakers_have_distinct_voices(template: str) -> None:
    """R4 Case A: the two speakers in every template get different voices."""
    voices = list(VOICE_MAP[template].values())
    assert len(set(voices)) == len(voices), (
        f"template {template} has duplicate voices: {voices}"
    )


def test_resolve_voice_unknown_template_raises() -> None:
    with pytest.raises(ValueError):
        resolve_voice("host", "nope")


def test_resolve_voice_unknown_speaker_falls_back_gracefully() -> None:
    """An unexpected speaker id degrades to the template's first voice, not a crash."""
    fallback = resolve_voice("mystery-speaker", "host_guest")
    assert fallback == VOICE_MAP["host_guest"]["host"]


def test_available_voices_has_nine_entries() -> None:
    """Spike confirmed 9 voices (Case A precondition)."""
    assert len(AVAILABLE_VOICES) == 9
    assert "mimo_default" in AVAILABLE_VOICES
