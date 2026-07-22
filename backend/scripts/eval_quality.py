"""LLM-as-judge 对话质量评估脚本（计划 §2.1 AC3 / P2.3）。

对一份或多份 transcript JSON 调用 LLM 打分。每份 transcript 输出五个维度
的整数分数（1-5）、平均分、以及一条简短中文评语。

评分维度：
* coherence         — 连贯性：上下文衔接是否自然、是否有跳跃或自相矛盾。
* informativeness   — 信息量：观点、数据、案例是否充实。
* reference         — 引用对方观点：是否积极回应对方具体说法。
* non_repetition    — 避免重复：是否原话/语义层面重复自己或对方。
* topic_advance     — 话题推进：是否通过追问 / 举例 / 对比让话题深入。

容错：
* LLM 输出非 JSON 时先做 markdown-fence / 散文嵌套兜底；全部失败则记
  ``parse_error`` 但不中断后续 transcript。
* 超时 / LLM 错误 / 解析错误均以结构化结果返回，不抛异常。

用法：
    python scripts/eval_quality.py transcripts/xxx.json [yyy.json ...]
    python scripts/eval_quality.py path/to/a.json --model gpt-4o-mini --timeout 60

环境变量：
    JUDGE_MODEL — 评分模型 id（默认 ``gpt-4o-mini``）。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
from pathlib import Path
from typing import Any, AsyncIterator, Callable, Optional

# Ensure backend root is importable when the script is run directly.
_BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

# Load .env so OPENAI_API_KEY / OPENAI_BASE_URL / JUDGE_MODEL are picked up
# the same way ``app.main`` picks them up at server start. Without this, the
# script must be run with env vars already exported.
try:
    from dotenv import load_dotenv  # type: ignore

    load_dotenv(_BACKEND_DIR / ".env")
except ImportError:  # pragma: no cover - python-dotenv is a project dep
    pass

from app.llm.client import LLMError, stream_chat  # noqa: E402

DEFAULT_JUDGE_MODEL: str = os.environ.get("JUDGE_MODEL") or "gpt-4o-mini"
DEFAULT_TEMPERATURE: float = 0.2
DEFAULT_TIMEOUT: float = 60.0

# Five scoring dimensions (key, 中文标签). Keys are stable identifiers used
# both in the prompt and in the JSON output.
DIMENSIONS: list[tuple[str, str]] = [
    ("coherence", "连贯性"),
    ("informativeness", "信息量"),
    ("reference", "引用对方观点"),
    ("non_repetition", "避免重复"),
    ("topic_advance", "话题推进"),
]


# Type alias for an async-streaming LLM callable matching ``stream_chat``.
LLMStreamFn = Callable[..., AsyncIterator[str]]


# ---------------------------------------------------------------------------
# Transcript loading
# ---------------------------------------------------------------------------


def _load_transcript(path: str | Path) -> tuple[str, str]:
    """读取 transcript JSON，返回 (topic, formatted_text)。

    Transcript 形状（与 ``emergence_metric.py`` 一致）：
    ``{"topic": str, "agents": [{"id","role"}], "messages": [{"speaker","content"}]}``。
    每条 message 渲染为 ``【<role>】<content>``，speaker → role 通过
    ``agents`` 列表映射；未匹配时回退到 speaker id 本身。
    """
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    topic = data.get("topic", "(未知话题)")
    agents: dict[str, str] = {}
    for a in data.get("agents", []) or []:
        if isinstance(a, dict):
            agents[a.get("id", "")] = a.get("role") or a.get("id", "") or ""
    messages = data.get("messages", []) or []
    lines: list[str] = []
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        speaker = msg.get("speaker", "?") or "?"
        role = agents.get(speaker, speaker)
        content = msg.get("content", "") or ""
        lines.append(f"【{role}】{content}")
    return topic, "\n".join(lines)


# ---------------------------------------------------------------------------
# Prompt construction
# ---------------------------------------------------------------------------


def _build_messages(topic: str, dialogue: str) -> list[dict[str, str]]:
    """构建评分 prompt：system 指令 + user 携带 topic / 对话文本。"""
    dim_list = "\n".join(
        f"- `{key}`: {zh}（1-5 整数，5 分最佳）" for key, zh in DIMENSIONS
    )
    system = (
        "你是一场双人中文访谈对话的质量评审。请基于下方对话文本，"
        "对五个维度依次打分（1-5 整数），并给出一条简短中文评语（<= 60 字）。\n"
        f"维度：\n{dim_list}\n\n"
        "评分参考：\n"
        "- 5 分：表现卓越，远超普通访谈水准。\n"
        "- 4 分：良好，符合高质量访谈预期。\n"
        "- 3 分：合格，但仍有明显改进空间。\n"
        "- 2 分：较差，存在明显问题。\n"
        "- 1 分：极差，几乎无可取之处。\n\n"
        "请严格仅返回以下 JSON（不要 markdown 代码块、不要任何额外文字）：\n"
        '{"coherence": int, "informativeness": int, "reference": int, '
        '"non_repetition": int, "topic_advance": int, "comment": "简短评语"}'
    )
    user = (
        f"【话题】{topic}\n\n"
        f"【对话】\n{dialogue}\n\n"
        "请按规则输出 JSON。"
    )
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ]


# ---------------------------------------------------------------------------
# JSON parsing with tolerance
# ---------------------------------------------------------------------------


# First ``{...}`` block (non-greedy, dot-all) for fallback extraction.
_JSON_OBJECT_RE: re.Pattern[str] = re.compile(r"\{.*?\}", re.DOTALL)


def parse_eval_json(raw: str) -> Optional[dict[str, Any]]:
    """解析 LLM 输出为 dict；失败返回 None。

    容忍：
    * 直接 JSON。
    * ```json ... ``` 包裹。
    * 散落在散文中的 ``{...}``（首个匹配胜出）。
    """
    if not raw or not raw.strip():
        return None

    def _try_load(s: str) -> Optional[dict[str, Any]]:
        try:
            data = json.loads(s)
        except json.JSONDecodeError:
            return None
        return data if isinstance(data, dict) else None

    direct = _try_load(raw)
    if direct is not None:
        return direct

    match = _JSON_OBJECT_RE.search(raw)
    if match:
        return _try_load(match.group(0))
    return None


def _coerce_score(data: dict[str, Any], key: str) -> Optional[int]:
    """抽取某一维的 1-5 整数分数；不合法返回 None。"""
    val = data.get(key)
    if isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        try:
            n = int(round(val))
        except (TypeError, ValueError):
            return None
        return n if 1 <= n <= 5 else None
    if isinstance(val, str):
        m = re.search(r"\d+", val)
        if m:
            n = int(m.group(0))
            return n if 1 <= n <= 5 else None
    return None


def normalize_scores(data: dict[str, Any]) -> dict[str, Any]:
    """从 LLM 解析结果中抽取 5 维分数 + 评语；缺失维度记 None。"""
    scores = {key: _coerce_score(data, key) for key, _ in DIMENSIONS}
    comment = data.get("comment", "")
    if not isinstance(comment, str):
        comment = str(comment) if comment is not None else ""
    return {**scores, "comment": comment.strip()}


def compute_average(scores: dict[str, Any]) -> Optional[float]:
    """对存在的维度计算平均分；全空返回 None。"""
    vals = [scores[k] for k, _ in DIMENSIONS if isinstance(scores.get(k), int)]
    if not vals:
        return None
    return sum(vals) / len(vals)


# ---------------------------------------------------------------------------
# Per-transcript evaluation
# ---------------------------------------------------------------------------


async def _evaluate(
    transcript_path: str | Path,
    *,
    model: str,
    temperature: float,
    timeout: float,
    stream_fn: Optional[LLMStreamFn] = None,
) -> dict[str, Any]:
    """对一份 transcript 打分；任何失败都以结构化 error 返回，不抛异常。"""
    fn: LLMStreamFn = stream_fn or stream_chat

    try:
        topic, dialogue = _load_transcript(transcript_path)
    except (OSError, json.JSONDecodeError) as exc:
        return {"path": str(transcript_path), "error": f"read_error: {exc}"}

    messages = _build_messages(topic, dialogue)

    async def _collect() -> str:
        parts: list[str] = []
        async for tok in fn(model, messages, temperature):
            if tok:
                parts.append(tok)
        return "".join(parts)

    try:
        raw = await asyncio.wait_for(_collect(), timeout=timeout)
    except asyncio.TimeoutError:
        return {"path": str(transcript_path), "error": "timeout"}
    except LLMError as exc:
        return {"path": str(transcript_path), "error": f"llm_error: {exc}"}
    except Exception as exc:
        # Catch-all so one bad transcript doesn't kill a batch run.
        return {"path": str(transcript_path), "error": f"error: {exc}"}

    parsed = parse_eval_json(raw)
    if parsed is None:
        return {
            "path": str(transcript_path),
            "error": "parse_error",
            "raw": raw[:300],
        }
    normalized = normalize_scores(parsed)
    avg = compute_average(normalized)
    return {
        "path": str(transcript_path),
        "topic": topic,
        "scores": {k: normalized[k] for k, _ in DIMENSIONS},
        "average": avg,
        "comment": normalized["comment"],
    }


async def _run_all(
    paths: list[str],
    *,
    model: str,
    temperature: float,
    timeout: float,
) -> list[dict[str, Any]]:
    return [
        await _evaluate(
            p, model=model, temperature=temperature, timeout=timeout
        )
        for p in paths
    ]


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _print_result(r: dict[str, Any]) -> None:
    print(f"\n=== {r['path']} ===")
    if "error" in r:
        print(f"  [error] {r['error']}")
        if "raw" in r:
            print(f"  raw (first 300 chars): {r['raw']}")
        return
    print(f"  话题: {r.get('topic', '?')}")
    print("  评分：")
    for key, zh in DIMENSIONS:
        v = r["scores"].get(key)
        vs = str(v) if v is not None else "N/A"
        print(f"    {zh:<8} ({key:<16}): {vs}")
    avg = r.get("average")
    if avg is not None:
        print(f"  平均分: {avg:.2f}")
    else:
        print("  平均分: N/A")
    print(f"  评语: {r.get('comment', '')}")


def main() -> int:
    ap = argparse.ArgumentParser(description="LLM-as-judge 对话质量评估（AC3）")
    ap.add_argument(
        "transcripts",
        nargs="+",
        help="transcript JSON 路径（一份或多份）",
    )
    ap.add_argument(
        "--model",
        default=DEFAULT_JUDGE_MODEL,
        help=f"评分模型（默认 {DEFAULT_JUDGE_MODEL}；env JUDGE_MODEL）",
    )
    ap.add_argument(
        "--temperature",
        type=float,
        default=DEFAULT_TEMPERATURE,
        help=f"评分采样温度（默认 {DEFAULT_TEMPERATURE}）",
    )
    ap.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_TIMEOUT,
        help=f"单份 transcript 评分超时秒数（默认 {DEFAULT_TIMEOUT}）",
    )
    args = ap.parse_args()

    results = asyncio.run(
        _run_all(
            args.transcripts,
            model=args.model,
            temperature=args.temperature,
            timeout=args.timeout,
        )
    )

    for r in results:
        _print_result(r)

    avgs = [r["average"] for r in results if isinstance(r.get("average"), float)]
    if avgs:
        overall = sum(avgs) / len(avgs)
        print(f"\n=== 总平均：{overall:.2f}（{len(avgs)} 份）===")
    else:
        print("\n=== 无有效平均分 ===")
    return 0


if __name__ == "__main__":
    sys.exit(main())
