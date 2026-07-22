"""Interruption mechanism: rule pre-filter + LLM judge + executor (P1.5).

Submodules (import directly; this ``__init__`` deliberately does not
re-export to avoid a circular import — ``dispatcher`` imports
``interruption.executor`` and ``interruption.judge_task`` imports
``dispatcher.JudgeCandidate`` / ``JudgeVerdict``):

* :mod:`app.interruption.rule_candidates` — cheap rule-based pre-filter
  (the candidate-points gate).
* :mod:`app.interruption.llm_judge` — JSON-mode LLM call deciding
  whether the other agent should interrupt.
* :mod:`app.interruption.judge_task` — long-running task draining
  ``judge_in_q`` and emitting verdicts on ``judge_out_q``.
* :mod:`app.interruption.executor` — single source of truth for the
  teardown sequence run when a verdict fires.
"""
