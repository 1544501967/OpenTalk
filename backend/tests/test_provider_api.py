"""Tests for the provider-config REST API (``GET / POST /api/provider``).

These tests MUST NOT touch the real ``backend/.env`` — every case sets
``OPENTALK_ENV_PATH`` (via monkeypatch) to a temp file and clears the LLM
client cache so cached singletons from sibling tests don't leak in.
"""

from __future__ import annotations

from pathlib import Path
from typing import List, Tuple

import pytest
from fastapi.testclient import TestClient

import app.main as main_module
from app.main import app
from app.env_config import atomic_write_env, parse_env_text


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point the provider API at a temp .env and clear cached state.

    Each test starts with an empty temp .env and a fresh ``_APP_CFG`` so the
    GET handler's fall-through to ``_APP_CFG`` doesn't surface a sibling
    test's leftovers.
    """
    env_path = tmp_path / ".env"
    env_path.write_text("", encoding="utf-8")
    monkeypatch.setenv("OPENTALK_ENV_PATH", str(env_path))

    # Snapshot + restore the global AppConfig and the LLM client cache so the
    # POST handler's reload can't poison sibling tests.
    saved_cfg = main_module._APP_CFG
    from app.llm import client as llm_client

    saved_client = llm_client._cached_client
    yield env_path
    main_module._APP_CFG = saved_cfg
    llm_client._cached_client = saved_client


@pytest.fixture
def client() -> TestClient:
    return TestClient(app)


# ---------------------------------------------------------------------------
# parse_env_text / atomic_write_env
# ---------------------------------------------------------------------------


def testparse_env_text_preserves_comments_and_blanks() -> None:
    text = (
        "# header comment\n"
        "\n"
        "OPENAI_API_KEY=sk-abc\n"
        "# mid comment\n"
        "MAIN_MODEL=gpt-4o-mini\n"
    )
    parsed = parse_env_text(text)
    keys = [k for k, _, _ in parsed if k]
    assert keys == ["OPENAI_API_KEY", "MAIN_MODEL"]
    # Comment + blank lines are preserved verbatim.
    raws = [r for _, _, r in parsed]
    assert "# header comment" in raws
    assert "" in raws
    assert "# mid comment" in raws


def testparse_env_text_strips_surrounding_quotes() -> None:
    parsed = parse_env_text('KEY="quoted value"\n')
    assert parsed[0][0] == "KEY"
    assert parsed[0][1] == "quoted value"


def test_atomic_write_updates_existing_key(tmp_path: Path) -> None:
    env = tmp_path / ".env"
    env.write_text(
        "# comment\nOPENAI_API_KEY=old\nOPENAI_BASE_URL=old-url\nMAIN_MODEL=old-m\nJUDGE_MODEL=old-j\n",
        encoding="utf-8",
    )

    present = atomic_write_env(
        env,
        {
            "OPENAI_API_KEY": "new",
            "OPENAI_BASE_URL": "new-url",
            "MAIN_MODEL": "new-m",
            "JUDGE_MODEL": "new-j",
        },
    )
    assert present == {
        "OPENAI_API_KEY": True,
        "OPENAI_BASE_URL": True,
        "MAIN_MODEL": True,
        "JUDGE_MODEL": True,
    }

    text = env.read_text(encoding="utf-8")
    parsed = {k: v for k, v, _ in parse_env_text(text) if k}
    assert parsed["OPENAI_API_KEY"] == "new"
    assert parsed["OPENAI_BASE_URL"] == "new-url"
    assert parsed["MAIN_MODEL"] == "new-m"
    assert parsed["JUDGE_MODEL"] == "new-j"
    # Comment preserved.
    assert "# comment" in text


def test_atomic_write_preserves_other_keys_and_comments(tmp_path: Path) -> None:
    env = tmp_path / ".env"
    env.write_text(
        "# keep me\nSOME_OTHER_KEY=keep\nOPENAI_API_KEY=old\n",
        encoding="utf-8",
    )
    atomic_write_env(env, {"OPENAI_API_KEY": "rotated"})
    text = env.read_text(encoding="utf-8")
    parsed = {k: v for k, v, _ in parse_env_text(text) if k}
    assert parsed["OPENAI_API_KEY"] == "rotated"
    assert parsed["SOME_OTHER_KEY"] == "keep"
    assert "# keep me" in text


def test_atomic_write_appends_missing_keys(tmp_path: Path) -> None:
    env = tmp_path / ".env"
    env.write_text("# only a comment\n", encoding="utf-8")
    present = atomic_write_env(
        env,
        {"OPENAI_API_KEY": "fresh", "OPENAI_BASE_URL": "u", "MAIN_MODEL": "m", "JUDGE_MODEL": "j"},
    )
    assert all(present.values())
    parsed = {k: v for k, v, _ in parse_env_text(env.read_text(encoding="utf-8")) if k}
    assert parsed == {
        "OPENAI_API_KEY": "fresh",
        "OPENAI_BASE_URL": "u",
        "MAIN_MODEL": "m",
        "JUDGE_MODEL": "j",
    }


def test_atomic_write_none_value_preserves_existing(tmp_path: Path) -> None:
    """``None`` in the updates dict means "leave existing value untouched"."""
    env = tmp_path / ".env"
    env.write_text("OPENAI_API_KEY=keep-me\nMAIN_MODEL=old\n", encoding="utf-8")
    present = atomic_write_env(
        env,
        {"OPENAI_API_KEY": None, "MAIN_MODEL": "new"},
    )
    assert present["OPENAI_API_KEY"] is True
    assert present["MAIN_MODEL"] is True
    parsed = {k: v for k, v, _ in parse_env_text(env.read_text(encoding="utf-8")) if k}
    assert parsed["OPENAI_API_KEY"] == "keep-me"
    assert parsed["MAIN_MODEL"] == "new"


def test_atomic_write_creates_file_when_missing(tmp_path: Path) -> None:
    env = tmp_path / "subdir" / ".env"
    present = atomic_write_env(env, {"OPENAI_API_KEY": "created"})
    assert present["OPENAI_API_KEY"] is True
    parsed = {k: v for k, v, _ in parse_env_text(env.read_text(encoding="utf-8")) if k}
    assert parsed["OPENAI_API_KEY"] == "created"


# ---------------------------------------------------------------------------
# POST /api/provider
# ---------------------------------------------------------------------------


def test_post_provider_writes_env_and_reloads(
    isolated_env: Path, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """POST writes the four keys, reloads ``_APP_CFG``, and clears LLM cache."""
    # Spy on reset_client_cache to confirm the POST handler invokes it.
    called: List[bool] = []
    original = main_module.reset_client_cache

    def spy() -> None:
        called.append(True)
        original()

    monkeypatch.setattr(main_module, "reset_client_cache", spy)

    response = client.post(
        "/api/provider",
        json={
            "provider": "custom",
            "api_key": "sk-post-123",
            "base_url": "https://example.com/v1",
            "main_model": "m1",
            "judge_model": "j1",
        },
    )
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert body["provider"] == "custom"
    assert body["base_url"] == "https://example.com/v1"
    assert body["main_model"] == "m1"
    assert body["judge_model"] == "j1"
    assert body["key_set"] is True
    # Never echo the key.
    assert "sk-post-123" not in response.text

    # .env contents updated.
    parsed = {k: v for k, v, _ in parse_env_text(isolated_env.read_text(encoding="utf-8")) if k}
    assert parsed["OPENAI_API_KEY"] == "sk-post-123"
    assert parsed["OPENAI_BASE_URL"] == "https://example.com/v1"
    assert parsed["MAIN_MODEL"] == "m1"
    assert parsed["JUDGE_MODEL"] == "j1"

    # _APP_CFG was reloaded with new values.
    assert main_module._APP_CFG.main_model == "m1"
    assert main_module._APP_CFG.judge_model == "j1"

    # reset_client_cache was invoked by the handler.
    assert called == [True]


def test_post_provider_empty_api_key_preserves_existing(
    isolated_env: Path, client: TestClient
) -> None:
    """Empty api_key in payload => existing key stays in .env."""
    isolated_env.write_text(
        "OPENAI_API_KEY=existing-secret\nOPENAI_BASE_URL=\nMAIN_MODEL=m\nJUDGE_MODEL=j\n",
        encoding="utf-8",
    )
    response = client.post(
        "/api/provider",
        json={
            "provider": "custom",
            "api_key": "",
            "base_url": "https://new.example.com/v1",
            "main_model": "m2",
            "judge_model": "j2",
        },
    )
    assert response.status_code == 200
    body = response.json()
    assert body["key_set"] is True

    parsed = {k: v for k, v, _ in parse_env_text(isolated_env.read_text(encoding="utf-8")) if k}
    assert parsed["OPENAI_API_KEY"] == "existing-secret"
    assert parsed["OPENAI_BASE_URL"] == "https://new.example.com/v1"
    assert parsed["MAIN_MODEL"] == "m2"
    assert parsed["JUDGE_MODEL"] == "j2"


def test_post_provider_atomic_when_target_unwritable(
    tmp_path: Path, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If the env rename / write fails the handler returns 500 and the
    existing .env (if any) is left intact — atomic write contract.
    """
    env = tmp_path / ".env"
    env.write_text("OPENAI_API_KEY=untouched\n", encoding="utf-8")
    monkeypatch.setenv("OPENTALK_ENV_PATH", str(env))

    # Force the rename to fail by removing write permission on the parent dir.
    # We do this by pointing OPENTALK_ENV_PATH at a path inside a read-only dir.
    ro_dir = tmp_path / "readonly"
    ro_dir.mkdir()
    ro_dir.chmod(0o555)
    ro_env = ro_dir / ".env"
    monkeypatch.setenv("OPENTALK_ENV_PATH", str(ro_env))

    try:
        response = client.post(
            "/api/provider",
            json={
                "provider": "custom",
                "api_key": "x",
                "base_url": "u",
                "main_model": "m",
                "judge_model": "j",
            },
        )
        assert response.status_code == 500
        # The original writable .env (outside the read-only dir) is untouched.
        assert "untouched" in env.read_text(encoding="utf-8")
    finally:
        ro_dir.chmod(0o755)


# ---------------------------------------------------------------------------
# GET /api/provider
# ---------------------------------------------------------------------------


def test_get_provider_returns_config_without_key(
    isolated_env: Path, client: TestClient
) -> None:
    """GET returns base_url/models + key_set flag; never returns key value."""
    isolated_env.write_text(
        "# comment\n"
        "OPENAI_API_KEY=secret-xyz\n"
        "OPENAI_BASE_URL=https://provider.example/v1\n"
        "MAIN_MODEL=main-m\n"
        "JUDGE_MODEL=judge-m\n",
        encoding="utf-8",
    )
    response = client.get("/api/provider")
    assert response.status_code == 200
    body = response.json()
    assert set(body.keys()) == {"base_url", "main_model", "judge_model", "key_set"}
    assert body["base_url"] == "https://provider.example/v1"
    assert body["main_model"] == "main-m"
    assert body["judge_model"] == "judge-m"
    assert body["key_set"] is True
    # No key value ever escapes.
    assert "secret-xyz" not in response.text


def test_get_provider_key_set_false_when_missing(
    isolated_env: Path, client: TestClient
) -> None:
    isolated_env.write_text(
        "OPENAI_BASE_URL=u\nMAIN_MODEL=m\nJUDGE_MODEL=j\n", encoding="utf-8"
    )
    response = client.get("/api/provider")
    body = response.json()
    assert body["key_set"] is False


def test_get_provider_uses_appcfg_when_env_missing(
    tmp_path: Path, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When .env has no values, GET falls back to in-memory _APP_CFG."""
    env_path = tmp_path / ".env"
    env_path.write_text("", encoding="utf-8")
    monkeypatch.setenv("OPENTALK_ENV_PATH", str(env_path))

    # Stub _APP_CFG with deterministic values.
    saved = main_module._APP_CFG

    class _Stub:
        openai_base_url = "stub-base-url"
        main_model = "stub-main"
        judge_model = "stub-judge"

    main_module._APP_CFG = _Stub()  # type: ignore[assignment]
    try:
        response = client.get("/api/provider")
        body = response.json()
        assert body["base_url"] == "stub-base-url"
        assert body["main_model"] == "stub-main"
        assert body["judge_model"] == "stub-judge"
        assert body["key_set"] is False
    finally:
        main_module._APP_CFG = saved
