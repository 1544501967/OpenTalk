"""Atomic ``.env`` read / parse / rewrite utilities (shared by provider APIs).

Extracted from ``app/main.py`` (P2 provider config) so the LLM provider
endpoint (``app/main.py``) and the TTS provider endpoint
(``app.routers.tts_provider``) share one implementation instead of
duplicating ~130 lines.

Pure functions over :class:`~pathlib.Path` / text — no FastAPI, no global
state — so they unit-test in isolation and never touch the real
``backend/.env`` (tests point ``OPENTALK_ENV_PATH`` at a tmp file).

Public API
----------
* :func:`resolve_env_path` — absolute path of the loaded ``.env``
  (``OPENTALK_ENV_PATH`` override for test isolation).
* :func:`parse_env_text` — ``(key, value, raw_line)`` triples; comment / blank
  lines preserved so the writer can reproduce the file byte-for-byte except
  for the keys being updated.
* :func:`render_env_lines` — inverse of :func:`parse_env_text`.
* :func:`atomic_write_env` — POSIX-atomic rewrite applying ``updates``;
  ``updates[key] = None`` means "leave existing value untouched".
"""

from __future__ import annotations

import os
import re
import tempfile
from pathlib import Path
from typing import Optional


def resolve_env_path() -> Path:
    """Return the absolute path of the ``.env`` the app loaded at startup.

    Mirrors ``pydantic-settings``' default (cwd-relative ``.env``) and exposes
    an override (``OPENTALK_ENV_PATH``) for tests so they never touch the real
    ``backend/.env``.
    """
    override = os.environ.get("OPENTALK_ENV_PATH")
    if override:
        return Path(override).expanduser().resolve()
    return Path.cwd() / ".env"


def parse_env_text(text: str) -> list[tuple[str, str, str]]:
    """Split ``.env`` text into ``(key, value, raw_line)`` triples.

    Preserves comment / blank lines by emitting ``("", "", raw_line)`` for
    them so the writer can reproduce the file byte-for-byte except for the
    keys being updated.

    A line is treated as a key assignment iff it matches ``^KEY=VALUE$``
    where KEY is ``[A-Za-z_][A-Za-z0-9_]*``. Surrounding whitespace around
    value is stripped; a single pair of surrounding quotes is removed.
    """
    parsed: list[tuple[str, str, str]] = []
    for raw in text.splitlines():
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            parsed.append(("", "", raw))
            continue
        if "=" not in raw:
            parsed.append(("", "", raw))
            continue
        head, _, tail = raw.partition("=")
        key = head.strip()
        if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", key):
            parsed.append(("", "", raw))
            continue
        # Strip a single pair of surrounding quotes (single or double) if present.
        value = tail.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        parsed.append((key, value, raw))
    return parsed


def render_env_lines(parsed: list[tuple[str, str, str]]) -> list[str]:
    """Reconstruct .env lines from the parsed structure (no trailing newline)."""
    out: list[str] = []
    for key, value, raw in parsed:
        if key:
            out.append(f"{key}={value}")
        else:
            out.append(raw)
    return out


def atomic_write_env(path: Path, updates: dict[str, Optional[str]]) -> dict[str, bool]:
    """Atomically rewrite ``path`` applying ``updates``.

    * ``updates[key] = "value"`` sets the key (inserted at end if absent).
    * ``updates[key] = None`` means "leave existing value untouched".

    Returns a dict mapping each updated key to whether it is now present
    in the file (used to report ``key_set`` to the caller). Other lines
    (comments, unrelated keys, blank lines) are preserved verbatim.

    Writes to a temp file in the same directory then ``os.replace`` swaps
    it into place — atomic on POSIX so a crash mid-write never leaves a
    half-edited ``.env``.
    """
    if path.exists():
        original = path.read_text(encoding="utf-8")
        parsed = parse_env_text(original)
    else:
        parsed = []

    # Apply in-place updates for existing keys; track which ones we still need
    # to append.
    still_to_set: dict[str, str] = {k: v for k, v in updates.items() if v is not None}
    new_parsed: list[tuple[str, str, str]] = []
    for key, value, raw in parsed:
        if key in still_to_set:
            new_parsed.append((key, still_to_set[key], f"{key}={still_to_set[key]}"))
            del still_to_set[key]
        else:
            new_parsed.append((key, value, raw))

    # Append any keys that weren't already present.
    needs_leading_blank = bool(new_parsed) and new_parsed[-1][2].strip() != ""
    for key, value in still_to_set.items():
        if needs_leading_blank:
            new_parsed.append(("", "", ""))
            needs_leading_blank = False
        line = f"{key}={value}"
        new_parsed.append((key, value, line))

    rendered = "\n".join(render_env_lines(new_parsed))
    if not rendered.endswith("\n"):
        rendered += "\n"

    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=path.name + ".", suffix=".tmp", dir=str(path.parent)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(rendered)
        os.replace(tmp_name, path)
    except Exception:
        # Best-effort cleanup of the temp file on failure path.
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise

    # Report presence for every key the caller asked about (incl. "leave alone").
    present: dict[str, bool] = {}
    final_keys = {k for k, _, _ in new_parsed if k}
    for k, v in updates.items():
        if v is not None:
            present[k] = bool(v)
        else:
            present[k] = k in final_keys and any(
                kk == k and vv for kk, vv, _ in new_parsed
            )
    return present


__all__ = [
    "resolve_env_path",
    "parse_env_text",
    "render_env_lines",
    "atomic_write_env",
]
