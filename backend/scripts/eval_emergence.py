"""涌现性度量脚本（计划 §2.1 AC1 / P3.2）。

对「同 topic + 同 template + 同 config」跑 N 次会话，收集 N 份 transcript
+ N 份打断事件序列，然后计算：

* 文本 diff（复用 :func:`scripts.emergence_metric.similarity`）：
  两两 ``1 - similarity`` 的列表 + 平均差异。AC1 阈值 ``avg_diff > 0.30``。
* 打断次数分布：N 次会话各自的打断数列表 + 均值 / 方差。
* 打断时机分布：所有 ``at_segment`` 值的频次（合并 N 次会话）。

输出报告 JSON 到 ``reports/emergence-{topic_slug}-{timestamp}.json``。

CLI:
    python scripts/eval_emergence.py "话题" --template host_guest -n 3 --budget 60

设计：数据采集 / 度量计算 / 报告落盘 三段解耦，便于单测注入 mock WS
client 而不触网。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import re
import statistics
import sys
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional

# Ensure backend root is importable when the script is run directly.
_BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

from scripts.emergence_metric import similarity  # noqa: E402

try:  # pragma: no cover - import-time only
    import websockets  # type: ignore
except ImportError:  # pragma: no cover
    websockets = None  # type: ignore


# ---------------------------------------------------------------------------
# Data shapes
# ---------------------------------------------------------------------------


@dataclass
class SessionRecord:
    """单次会话采集结果。

    Attributes
    ----------
    topic, template:
        Echo of the request parameters.
    messages:
        Ordered ``[{speaker, content}]`` list — same shape as
        ``transcripts/*.json#messages`` so we can reuse
        :func:`emergence_metric.similarity`.
    interruptions:
        ``[{by, target, at_segment, reason, ...}]`` list — every
        ``interruption`` event received during the session.
    error:
        Optional error string for **genuine** failures (server_error /
        ws_error / recv_error). A budget-truncated session is NOT an
        error: it still yields comparable transcript data for emergence
        measurement (see ``terminated_by``).
    terminated_by:
        How the session ended: ``"session_ended"`` (server-terminated
        cleanly), ``"budget"`` (we imposed a stop_session on budget
        expiry), ``"error"`` (an error event or WS exception broke the
        loop), or ``None`` (collect loop exited for some other reason).
    """

    topic: str
    template: str
    messages: list[dict[str, Any]] = field(default_factory=list)
    interruptions: list[dict[str, Any]] = field(default_factory=list)
    error: Optional[str] = None
    terminated_by: Optional[str] = None

    def transcript_text(self) -> str:
        """Render messages as ``speaker: content`` lines (matches
        :func:`scripts.emergence_metric.transcript_text` shape)."""
        return "\n".join(
            f"{m.get('speaker')}: {m.get('content', '')}" for m in self.messages
        )


# A WS collector callable: opens a session, returns one SessionRecord.
# Pluggable so tests can inject a fake without touching the network.
CollectFn = Callable[..., Awaitable[SessionRecord]]


# ---------------------------------------------------------------------------
# Emergence metric computation (pure)
# ---------------------------------------------------------------------------


def _pairwise_diffs(texts: list[str]) -> list[float]:
    """For N texts, return N*(N-1)/2 ``1 - similarity`` diffs.

    Reuses :func:`scripts.emergence_metric.similarity` (SequenceMatcher
    ratio) so the number is directly comparable to AC1's 0.30 threshold.
    """
    diffs: list[float] = []
    n = len(texts)
    for i in range(n):
        for j in range(i + 1, n):
            diffs.append(1.0 - similarity(texts[i], texts[j]))
    return diffs


def compute_emergence_report(
    *,
    topic: str,
    template: str,
    n_requested: int,
    sessions: list[SessionRecord],
) -> dict[str, Any]:
    """Build the emergence report dict from N session records.

    Sessions with a hard ``error`` (server_error / ws_error / recv_error)
    are excluded from text-diff / interruption statistics. Budget-truncated
    sessions (``terminated_by == 'budget'``) **are** included: they yield
    partial-but-comparable transcripts and the whole point of an emergence
    measurement is comparing run-to-run variance, so truncating at a fixed
    budget is a feature, not a bug. Each session's ``terminated_by`` is
    surfaced in the per-session summary so callers can see the mix.

    If fewer than 2 valid sessions remain, ``pairwise_diffs`` is an empty
    list and ``avg_diff`` is ``None``.
    """
    valid = [s for s in sessions if s.error is None]
    n_valid = len(valid)
    n_failed = len(sessions) - n_valid

    texts = [s.transcript_text() for s in valid]
    pairwise_diffs = _pairwise_diffs(texts)
    avg_diff = (
        sum(pairwise_diffs) / len(pairwise_diffs) if pairwise_diffs else None
    )

    interruption_counts = [len(s.interruptions) for s in valid]
    interruption_count_mean: Optional[float] = (
        statistics.fmean(interruption_counts) if interruption_counts else None
    )
    interruption_count_variance: Optional[float] = (
        statistics.pvariance(interruption_counts)
        if interruption_counts
        else None
    )

    # Timing distribution across all sessions (Counter → dict keyed by str
    # segment index; JSON-friendly).
    timing_counter: Counter[str] = Counter()
    for s in valid:
        for ev in s.interruptions:
            seg = ev.get("at_segment")
            if seg is None:
                continue
            timing_counter[str(seg)] += 1
    # Preserve insertion order (Python dicts do); sort by integer segment
    # for readability.
    interruption_timing_segments: dict[str, int] = {
        k: v
        for k, v in sorted(
            timing_counter.items(), key=lambda kv: int(kv[0]) if kv[0].isdigit() else 0
        )
    }

    return {
        "topic": topic,
        "template": template,
        "n_requested": n_requested,
        "n_completed": n_valid,
        "n_failed": n_failed,
        "pairwise_diffs": pairwise_diffs,
        "avg_diff": avg_diff,
        "ac1_threshold": 0.30,
        "ac1_met": bool(avg_diff is not None and avg_diff > 0.30),
        "interruption_counts": interruption_counts,
        "interruption_count_mean": interruption_count_mean,
        "interruption_count_variance": interruption_count_variance,
        "interruption_timing_segments": interruption_timing_segments,
        # Per-session summaries for downstream inspection / debugging.
        "sessions": [
            {
                "index": idx,
                "error": s.error,
                "terminated_by": s.terminated_by,
                "message_count": len(s.messages),
                "interruption_count": len(s.interruptions),
            }
            for idx, s in enumerate(sessions)
        ],
    }


# ---------------------------------------------------------------------------
# Report IO
# ---------------------------------------------------------------------------


_SLUG_RE: re.Pattern[str] = re.compile(r"[^A-Za-z0-9]+")


def slugify(text: str, max_len: int = 40) -> str:
    """Topic → ASCII-safe slug for filename.

    Chinese / non-ASCII chars collapse to ``-`` so the filename is portable
    across filesystems. Empty slug falls back to ``topic``.
    """
    slug = _SLUG_RE.sub("-", text.strip()).strip("-")
    if not slug:
        slug = "topic"
    return slug[:max_len]


def build_report_path(
    topic: str, out_dir: str | Path, timestamp: Optional[str] = None
) -> Path:
    """``reports/emergence-{slug}-{YYYYmmddTHHMMSSZ}.json`` path."""
    ts = timestamp or datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return Path(out_dir) / f"emergence-{slugify(topic)}-{ts}.json"


def write_report(report: dict[str, Any], out_path: str | Path) -> Path:
    """Pretty-print JSON to ``out_path`` (mkdir parents)."""
    p = Path(out_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return p


# ---------------------------------------------------------------------------
# WS session collector
# ---------------------------------------------------------------------------


async def collect_one_session(
    *,
    url: str,
    topic: str,
    template: str,
    config: Optional[dict[str, Any]] = None,
    max_turns: Optional[int] = None,
    budget: float = 120.0,
    ws_connect_fn: Optional[Callable[[str], Awaitable[Any]]] = None,
) -> SessionRecord:
    """Open one WS session, drive it to ``session_ended``, return the record.

    Parameters
    ----------
    url:
        ``ws://host:port/ws/session`` endpoint.
    topic, template, config, max_turns:
        Forwarded as the ``start_session`` payload.
    budget:
        Hard wall-clock budget in seconds. On expiry we send ``stop_session``
        and accept whatever arrived as the transcript (marked with
        ``error='budget_exceeded'`` so the report flags it as partial).
    ws_connect_fn:
        Optional injection point returning an async context manager that
        yields a WS client with ``send`` / ``recv``. Defaults to
        ``websockets.connect``. **Tests inject a fake here.**
    """
    if ws_connect_fn is None:
        if websockets is None:  # pragma: no cover
            raise RuntimeError(
                "websockets library not installed; pip install websockets"
            )
        ws_connect_fn = websockets.connect  # type: ignore[assignment]

    record = SessionRecord(topic=topic, template=template)

    start_payload: dict[str, Any] = {
        "type": "start_session",
        "topic": topic,
        "template": template,
    }
    if config is not None:
        start_payload["config"] = config
    if max_turns is not None:
        start_payload["max_turns"] = max_turns

    deadline = time.monotonic() + budget
    stopped = False

    try:
        async with ws_connect_fn(url) as ws:
            await ws.send(json.dumps(start_payload))
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    if not stopped:
                        try:
                            await ws.send(json.dumps({"type": "stop_session"}))
                        except Exception:
                            pass
                        stopped = True
                    # Budget expired — record as budget-terminated (NOT an
                    # error: a partial transcript is still valid for
                    # emergence measurement). The messages / interruptions
                    # collected so far are kept; ``terminated_by`` lets the
                    # report flag the session as budget-truncated.
                    record.terminated_by = record.terminated_by or "budget"
                    break
                try:
                    raw = await asyncio.wait_for(
                        ws.recv(), timeout=min(remaining + 1.0, 30.0)
                    )
                except asyncio.TimeoutError:
                    continue
                except Exception as exc:  # pragma: no cover - net-specific
                    record.error = record.error or f"recv_error: {exc}"
                    record.terminated_by = "error"
                    break
                try:
                    evt = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if not isinstance(evt, dict):
                    continue
                et = evt.get("type")
                if et == "sentence":
                    record.messages.append(
                        {
                            "speaker": evt.get("speaker"),
                            "content": evt.get("text", ""),
                        }
                    )
                elif et == "interruption":
                    record.interruptions.append(
                        {
                            "by": evt.get("by"),
                            "target": evt.get("target"),
                            "at_segment": evt.get("at_segment"),
                            "reason": evt.get("reason"),
                        }
                    )
                elif et == "error":
                    record.error = record.error or (
                        f"server_error: {evt.get('code')}: {evt.get('message')}"
                    )
                    record.terminated_by = "error"
                    break
                elif et == "session_ended":
                    record.terminated_by = "session_ended"
                    break
    except Exception as exc:  # pragma: no cover - net-specific
        record.error = record.error or f"ws_error: {exc}"
        record.terminated_by = "error"

    return record


async def run_n_sessions(
    *,
    url: str,
    topic: str,
    template: str,
    config: Optional[dict[str, Any]] = None,
    max_turns: Optional[int] = None,
    n: int = 3,
    budget: float = 120.0,
    ws_connect_fn: Optional[Callable[[str], Awaitable[Any]]] = None,
) -> list[SessionRecord]:
    """Run ``n`` sessions sequentially; return their records in order.

    Sequential on purpose: concurrent sessions against a local backend
    would share resources and perturb timing-sensitive interruption
    behavior, biasing the emergence measurement.
    """
    records: list[SessionRecord] = []
    for _ in range(n):
        rec = await collect_one_session(
            url=url,
            topic=topic,
            template=template,
            config=config,
            max_turns=max_turns,
            budget=budget,
            ws_connect_fn=ws_connect_fn,
        )
        records.append(rec)
    return records


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _default_out_dir() -> Path:
    """``reports/`` next to the backend root (cwd at script invocation)."""
    return Path.cwd() / "reports"


def _print_summary(report: dict[str, Any], out_path: Path) -> None:
    print("=" * 60)
    print(f"涌现性报告 — topic={report['topic']!r} template={report['template']!r}")
    print(f"  请求次数: {report['n_requested']}  完成: {report['n_completed']}  失败: {report['n_failed']}")
    avg = report["avg_diff"]
    if avg is None:
        print("  平均差异: N/A（不足 2 份有效 transcript）")
    else:
        verdict = "✅ AC1 达标" if report["ac1_met"] else "⚠️ AC1 未达标"
        print(f"  平均差异: {avg:.3f}  (阈值 {report['ac1_threshold']:.2f})  -> {verdict}")
    counts = report["interruption_counts"]
    if counts:
        print(
            f"  打断次数分布: {counts}  "
            f"均值={report['interruption_count_mean']:.2f}  "
            f"方差={report['interruption_count_variance']:.2f}"
        )
    timing = report["interruption_timing_segments"]
    if timing:
        print(f"  打断时机分布 (segment → count): {timing}")
    print(f"报告已写入: {out_path}")


def main() -> int:
    ap = argparse.ArgumentParser(description="涌现性度量（计划 §2.1 AC1 / P3.2）")
    ap.add_argument("topic", help="对话话题")
    ap.add_argument(
        "--template",
        default="host_guest",
        help="persona template id (host_guest / debate / teacher_student / casual_chat)",
    )
    ap.add_argument(
        "-n",
        "--runs",
        type=int,
        default=3,
        help="重复运行次数（默认 3）",
    )
    ap.add_argument(
        "--budget",
        type=float,
        default=60.0,
        help="单次会话时间预算（秒，默认 60）",
    )
    ap.add_argument(
        "--url",
        default="ws://localhost:8000/ws/session",
        help="WS 端点（默认 ws://localhost:8000/ws/session）",
    )
    ap.add_argument(
        "--max-turns",
        type=int,
        default=None,
        help="可选：覆盖 start_session.max_turns",
    )
    ap.add_argument(
        "--interrupt-frequency",
        type=float,
        default=None,
        help="可选：覆盖 start_session.config.interrupt_frequency",
    )
    ap.add_argument(
        "--out-dir",
        default=None,
        help="报告输出目录（默认 ./reports）",
    )
    args = ap.parse_args()

    if args.runs < 1:
        print("--runs 必须 >= 1", file=sys.stderr)
        return 2

    config: Optional[dict[str, Any]] = None
    if args.interrupt_frequency is not None:
        config = {"interrupt_frequency": float(args.interrupt_frequency)}

    out_dir = Path(args.out_dir) if args.out_dir else _default_out_dir()

    t0 = time.time()
    sessions = asyncio.run(
        run_n_sessions(
            url=args.url,
            topic=args.topic,
            template=args.template,
            config=config,
            max_turns=args.max_turns,
            n=args.runs,
            budget=args.budget,
        )
    )
    elapsed = time.time() - t0

    report = compute_emergence_report(
        topic=args.topic,
        template=args.template,
        n_requested=args.runs,
        sessions=sessions,
    )
    report["wall_clock_seconds"] = elapsed
    report["budget_per_session"] = args.budget

    out_path = build_report_path(args.topic, out_dir)
    write_report(report, out_path)
    _print_summary(report, out_path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
