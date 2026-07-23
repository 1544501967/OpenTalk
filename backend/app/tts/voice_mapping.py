"""Voice + tone mapping for the MiMo TTS pipeline (plan §4 / P-TTS3 / R3 spike).

Spike decision (2026-07-22, Case A — 9 voices confirmed available)::

    [mimo_default, 冰糖, 茉莉, 苏打, 白桦, Mia, Chloe, Milo, Dean]

Because ≥2 voices are available we use **Case A**: host/guest (i.e. the two
speakers in any template) get **different** voices, so listeners can tell the
two speakers apart by timbre alone. Chinese dialogue uses the Chinese-named
voices (白桦 / 茉莉 / 苏打 / 冰糖); the casual_chat template uses the
English-named pair (Milo / Chloe) for variety.

This module is intentionally pure (constants + two resolver functions) so it
is trivially unit-testable and never touches the network.
"""

from __future__ import annotations

import logging
import os

logger = logging.getLogger("opentalk.tts.voice")

# The 9 MiMo voices confirmed by the 2026-07-22 spike. Exposed for tests /
# future "voice picker" UI; the resolvers below only ever hand out members of
# this set.
AVAILABLE_VOICES: tuple[str, ...] = (
    "mimo_default",
    "冰糖",
    "茉莉",
    "苏打",
    "白桦",
    "Mia",
    "Chloe",
    "Milo",
    "Dean",
)

# Template → {speaker_id: voice}. The speaker ids are the stable
# ``Agent.id`` values emitted into the transcript's ``messages[].speaker``
# (host/guest, pro/con, teacher/student, a/b). Within every template the two
# speakers map to **distinct** voices (Case A requirement).
VOICE_MAP: dict[str, dict[str, str]] = {
    "host_guest": {"host": "白桦", "guest": "茉莉"},
    "debate": {"pro": "苏打", "con": "冰糖"},
    "teacher_student": {"teacher": "白桦", "student": "茉莉"},
    "casual_chat": {"a": "Milo", "b": "Chloe"},
}

# Template → MiMo "user" tone description. This string becomes the
# ``role:user`` message sent ahead of the ``role:assistant`` text-to-speak,
# steering prosody without a second LLM pass (plan §3 Must NOT Have).
TONE_PRESETS: dict[str, str] = {
    "host_guest": "温和、专业的访谈语气，节奏平稳",
    "debate": "激烈交锋的辩论语气，语速较快、强调重音",
    "teacher_student": "稳重清晰的讲解语气，慢速、咬字清楚",
    "casual_chat": "轻松随意的闲聊语气，自然口语化",
}


def resolve_voice(speaker: str, template: str) -> str:
    """Return the MiMo voice id for ``speaker`` under ``template``.

    Unknown template → ``ValueError`` (matches the persona registry contract).
    Unknown speaker (e.g. a transcript with an unexpected speaker id) falls
    back to the template's first-listed voice and logs a warning so synthesis
    never crashes on a single bad row — graceful degradation per plan §3.
    """
    try:
        voices = VOICE_MAP[template]
    except KeyError as exc:
        raise ValueError(
            f"unknown template: {template!r}. "
            f"Supported: {sorted(VOICE_MAP.keys())}"
        ) from exc
    # Env override (provider-config API): TTS_VOICE_PRIMARY / TTS_VOICE_SECONDARY
    # apply to the first / second speaker of any template, so two configured
    # voices cover all templates uniformly. Both must be set to take effect.
    primary = os.environ.get("TTS_VOICE_PRIMARY")
    secondary = os.environ.get("TTS_VOICE_SECONDARY")
    if primary and secondary:
        speaker_order = list(voices.keys())
        if speaker == speaker_order[0]:
            return primary
        if len(speaker_order) > 1 and speaker == speaker_order[1]:
            return secondary
        # Speaker not in the first two slots under override → fall through to
        # the default lookup + fallback below.
    voice = voices.get(speaker)
    if voice is None:
        fallback = next(iter(voices.values()))
        logger.warning(
            "unknown speaker %r for template %r; falling back to voice %r",
            speaker,
            template,
            fallback,
        )
        return fallback
    return voice


def resolve_tone(template: str) -> str:
    """Return the MiMo tone-preset string for ``template``.

    Unknown template → ``ValueError`` (matches the persona registry contract).
    """
    try:
        return TONE_PRESETS[template]
    except KeyError as exc:
        raise ValueError(
            f"unknown template: {template!r}. "
            f"Supported: {sorted(TONE_PRESETS.keys())}"
        ) from exc


__all__ = [
    "AVAILABLE_VOICES",
    "VOICE_MAP",
    "TONE_PRESETS",
    "resolve_voice",
    "resolve_tone",
]
