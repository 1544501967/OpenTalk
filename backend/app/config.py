"""Application configuration schemas.

Two Pydantic schemas live here:

* ``InterruptConfig`` — every tunable parameter of the interruption mechanism.
  This schema is shared between front-end and back-end (see plan §4.5 naming
  table — it is the authoritative source of field names).
* ``AppConfig`` — runtime environment configuration (OpenAI credentials,
  model names) read from environment variables via ``pydantic-settings``.
"""

from __future__ import annotations

from typing import Optional

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


# Default candidate-rule switches. Keys are stable identifiers consumed by
# ``app.interruption.rule_candidates``; values can be toggled at runtime via
# WebSocket ``update_config`` events.
_DEFAULT_CANDIDATE_RULES: dict[str, bool] = {
    "question_mark": True,        # Sentence ends with ? / ？
    "rhetorical_question": True,  # Rhetorical / counter-question patterns
    "topic_transition": True,     # Topic-transition cue words
    "long_monologue": True,       # Hit ``max_monologue_sentences``
    "keyword_trigger": False,     # Configurable keyword list (P2)
}


class InterruptConfig(BaseSettings):
    """Authoritative interruption-tuning schema (plan §4.5)."""

    model_config = SettingsConfigDict(env_prefix="INTERRUPT_", extra="ignore")

    # Probability threshold for firing an interruption once a candidate point
    # passes the rule pre-filter and judge agrees. Higher => more eager.
    interrupt_frequency: float = Field(
        default=0.3, ge=0.0, le=1.0,
        description="Base probability of firing an interruption at a candidate point.",
    )
    candidate_rules: dict[str, bool] = Field(
        default_factory=lambda: dict(_DEFAULT_CANDIDATE_RULES),
        description="Per-rule on/off switches for the rule pre-filter.",
    )
    judge_temperature: float = Field(
        default=0.3, ge=0.0, le=2.0,
        description="Sampling temperature for the judge LLM call.",
    )
    max_consecutive_interruptions: int = Field(
        default=2, ge=0,
        description="Hard cap on consecutive interruptions before forcing a full turn.",
    )
    min_turn_sentences: int = Field(
        default=1, ge=1,
        description="Minimum sentences a speaker must produce before becoming interruptible.",
    )
    max_monologue_sentences: int = Field(
        default=8, ge=1,
        description="Hard cap on sentences per speaker before forced turn-switch.",
    )
    cooldown_sentences: int = Field(
        default=2, ge=0,
        description="Sentences after an interruption during which the new speaker cannot be re-interrupted.",
    )
    version: int = Field(
        default=1, ge=1,
        description="Monotonically increasing config version, bumped on each hot-update.",
    )


class AppConfig(BaseSettings):
    """Runtime environment configuration (OpenAI credentials, model names)."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    openai_api_key: Optional[str] = Field(default=None, alias="OPENAI_API_KEY")
    openai_base_url: Optional[str] = Field(default=None, alias="OPENAI_BASE_URL")
    main_model: str = Field(default="gpt-4.1-mini", alias="MAIN_MODEL")
    judge_model: str = Field(default="gpt-4o-mini", alias="JUDGE_MODEL")


def load_app_config() -> AppConfig:
    """Convenience loader; ``AppConfig()`` already reads env / .env automatically."""
    return AppConfig()
