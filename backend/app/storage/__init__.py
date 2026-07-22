"""SQLite-backed session history store (plan: history API).

Public API lives in :mod:`app.storage.db`:

* :func:`init_db`           — create the sqlite file + ``sessions`` table
* :func:`save_session`      — upsert one session metadata row
* :func:`list_sessions`     — filtered + paginated listing (newest first)
* :func:`get_session`       — single-row lookup
* :func:`delete_session`    — drop row + delete transcript/audio files
* :func:`update_audio_path` — patch audio path after TTS completes
* :func:`count_sessions`    — total row count for the list endpoint's ``total``
"""

from app.storage.db import (  # noqa: F401  (re-export)
    count_sessions,
    delete_session,
    get_session,
    init_db,
    list_sessions,
    save_session,
    update_audio_path,
)

__all__ = [
    "init_db",
    "save_session",
    "list_sessions",
    "get_session",
    "delete_session",
    "update_audio_path",
    "count_sessions",
]
