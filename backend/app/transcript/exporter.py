"""Transcript exporter (plan §4.4, §4.4.1, §5 P1.6).

Serializes a :class:`SessionTranscript` (read from the accumulator) to one
of two on-disk JSON artifacts:

* **Production view** — ``{session_id}.json``. Drops the debug-only fields
  listed in plan §4.4.1 (``dropped_tail`` / ``rule_matched`` /
  ``judge_raw_output`` / ``judge_latency_ms``).
* **Debug view** — ``{session_id}.debug.json``. Full fidelity, all fields.

Both views validate against the same JSON schema
(:file:`transcript.schema.json`) because the debug-only fields are optional
in the schema.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

import jsonschema

from app.transcript.accumulator import TranscriptAccumulator
from app.transcript.schema import SessionTranscript

logger = logging.getLogger("opentalk.transcript")

# Resolved once at import time; the schema ships next to this module.
SCHEMA_PATH: Path = Path(__file__).parent / "transcript.schema.json"

# Fields stripped from the production view (plan §4.4.1). Listed by
# (parent_dict_key, field_name) so we can target messages vs interruptions.
_DEBUG_ONLY_MESSAGE_FIELDS: tuple[str, ...] = ("dropped_tail",)
_DEBUG_ONLY_INTERRUPTION_FIELDS: tuple[str, ...] = (
    "rule_matched",
    "judge_raw_output",
    "judge_latency_ms",
)

VALID_VIEWS: frozenset[str] = frozenset({"production", "debug"})


def _strip_debug_fields(data: dict[str, Any]) -> dict[str, Any]:
    """Return a shallow copy of ``data`` with debug-only fields removed.

    ``data`` is a ``model_dump(mode='json')`` payload; the debug fields
    live at fixed paths (``messages[*].dropped_tail`` and
    ``interruptions[*].{rule_matched, judge_raw_output, judge_latency_ms}``).
    """
    out = dict(data)
    new_messages = []
    for msg in out.get("messages", []):
        m = dict(msg)
        for f in _DEBUG_ONLY_MESSAGE_FIELDS:
            m.pop(f, None)
        new_messages.append(m)
    out["messages"] = new_messages

    new_intrs = []
    for intr in out.get("interruptions", []):
        i = dict(intr)
        for f in _DEBUG_ONLY_INTERRUPTION_FIELDS:
            i.pop(f, None)
        new_intrs.append(i)
    out["interruptions"] = new_intrs
    return out


def _load_schema() -> dict[str, Any]:
    """Load and cache the JSON schema from :data:`SCHEMA_PATH`."""
    with SCHEMA_PATH.open("r", encoding="utf-8") as f:
        return json.load(f)


def export(
    accumulator: TranscriptAccumulator,
    view: str = "production",
    out_dir: str | Path = "transcripts",
    *,
    partial: bool = False,
) -> Path:
    """Serialize the accumulator's transcript to ``out_dir`` and validate it.

    Parameters
    ----------
    accumulator:
        Source of truth — its :meth:`get_transcript` must return a complete
        :class:`SessionTranscript`.
    view:
        ``"production"`` (default) or ``"debug"``. Selects filename + field
        set per plan §4.4.1.
    out_dir:
        Target directory; created (``parents=True``) if missing.
    partial:
        P3.3: when True, additionally write
        ``{session_id}.partial.json`` containing the same payload as the
        production view. Plan §4.2 "任意异常路径必须经过 STOPPING→STOPPED
        → export_partial()". The main ``{session_id}.json`` is still
        written so existing consumers (incl. tests) keep working — the
        ``.partial.json`` filename acts as an explicit "this transcript
        was truncated by an error" marker for downstream tooling.

    Returns
    -------
    Path
        Absolute path of the **primary** written JSON file (the partial
        path when ``partial=True``, otherwise the production/debug path).

    Raises
    ------
    ValueError
        If ``view`` is unknown.
    jsonschema.ValidationError
        If the payload (after view-specific stripping) does not satisfy the
        JSON schema — i.e. the accumulator produced inconsistent state.
    """
    if view not in VALID_VIEWS:
        raise ValueError(f"unknown view {view!r}; expected one of {sorted(VALID_VIEWS)}")

    transcript: SessionTranscript = accumulator.get_transcript()
    raw: dict[str, Any] = transcript.model_dump(mode="json")

    # Compute the production payload first; the debug payload is just ``raw``.
    production = _strip_debug_fields(raw)

    # Schema is permissive (debug fields optional) — both views must validate.
    schema = _load_schema()
    jsonschema.validate(production, schema)
    if view == "debug":
        jsonschema.validate(raw, schema)

    out_path_dir = Path(out_dir)
    out_path_dir.mkdir(parents=True, exist_ok=True)

    if view == "production":
        filename = f"{transcript.session_id}.json"
        payload = production
    else:
        filename = f"{transcript.session_id}.debug.json"
        payload = raw

    out_path = out_path_dir / filename
    with out_path.open("w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
        f.write("\n")

    # P3.3: explicit partial marker. Same content as the production view;
    # the filename itself signals "session did not finish cleanly".
    partial_path: Path | None = None
    if partial:
        partial_filename = f"{transcript.session_id}.partial.json"
        partial_path = out_path_dir / partial_filename
        with partial_path.open("w", encoding="utf-8") as f:
            json.dump(production, f, ensure_ascii=False, indent=2)
            f.write("\n")
        logger.info(
            "transcript partial marker written: path=%s bytes=%d",
            partial_path,
            partial_path.stat().st_size,
        )

    logger.info(
        "transcript exported: view=%s path=%s bytes=%d partial=%s",
        view,
        out_path,
        out_path.stat().st_size,
        partial,
    )
    return partial_path if partial else out_path


__all__ = ["export", "SCHEMA_PATH", "VALID_VIEWS"]
