"""Tests for ``GET /api/templates`` (plan §3 / P3.1).

The endpoint exposes the registry in :mod:`app.agents.personas` so the
front-end can populate its template dropdown dynamically instead of
hardcoding.
"""

from __future__ import annotations

from fastapi.testclient import TestClient

from app.main import app


def test_get_templates_returns_four_entries() -> None:
    client = TestClient(app)
    resp = client.get("/api/templates")
    assert resp.status_code == 200
    body = resp.json()
    assert "templates" in body
    items = body["templates"]
    assert len(items) == 4
    ids = [item["id"] for item in items]
    assert ids == ["host_guest", "debate", "teacher_student", "casual_chat"]


def test_get_templates_entry_shape() -> None:
    client = TestClient(app)
    items = client.get("/api/templates").json()["templates"]
    for item in items:
        assert {"id", "name", "description"} <= set(item.keys())
        assert isinstance(item["id"], str) and item["id"]
        assert isinstance(item["name"], str) and item["name"]
        assert isinstance(item["description"], str) and item["description"]


def test_get_templates_host_guest_first() -> None:
    """Order keeps host_guest at index 0 for backward compatibility."""
    client = TestClient(app)
    items = client.get("/api/templates").json()["templates"]
    assert items[0]["id"] == "host_guest"


def test_get_templates_covers_new_templates() -> None:
    client = TestClient(app)
    items = client.get("/api/templates").json()["templates"]
    ids = {item["id"] for item in items}
    assert {"debate", "teacher_student", "casual_chat"} <= ids
