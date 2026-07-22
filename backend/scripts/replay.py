"""从 transcript JSON 重放对话（调试 / 回看工具）。

把一次会话的 transcript 重新打印成可读的对话流（含打断标注），方便：
- 回看刚跑的会话发生了什么
- 对比不同 config / template 的对话质感
- 调试打断时机、丢弃段、发言权切换

用法:
    python scripts/replay.py transcripts/<session_id>.json
    python scripts/replay.py transcripts/<session_id>.json --debug   # 含 judge 原始输出等
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

# Speaker 颜色（终端 ANSI）。可被 NO_COLOR 关闭。
_COLORS = {"host": "\033[36m", "guest": "\033[35m", "pro": "\033[36m", "con": "\033[35m",
           "teacher": "\033[36m", "student": "\033[35m", "a": "\033[36m", "b": "\033[35m"}
_RESET = "\033[0m"


def _c(speaker: str, text: str) -> str:
    if not sys.stdout.isatty() or "NO_COLOR" in __import__("os").environ:
        return text
    return f"{_COLORS.get(speaker, '')}{text}{_RESET}"


def replay(path: str, debug: bool = False) -> int:
    p = Path(path)
    if not p.is_file():
        print(f"找不到 transcript: {path}", file=sys.stderr)
        return 2
    data = json.loads(p.read_text(encoding="utf-8"))

    session_id = data.get("session_id", "")
    topic = data.get("topic", "")
    template = data.get("template", "")
    messages = data.get("messages", [])
    interruptions = data.get("interruptions", [])
    metrics = data.get("metrics", {})

    print(f"会话 {session_id}  |  话题: {topic}  |  模板: {template}")
    print(f"消息 {len(messages)} 轮  |  打断 {len(interruptions)} 次")
    print("=" * 64)

    # 建 (at_message, at_segment) → interruption 索引，便于在对应句后插入打断标注。
    intr_by_pos: dict[tuple[str, int], dict] = {}
    for intr in interruptions:
        intr_by_pos[(intr.get("at_message", ""), intr.get("at_segment", -1))] = intr

    for m in messages:
        speaker = m.get("speaker", "?")
        role = m.get("role", "")
        print(f"\n── {speaker}（{role}）发言 ──")
        msg_id = m.get("id", "")
        for seg in m.get("segments", []):
            order = seg.get("order", -1)
            text = seg.get("text", "")
            tag = " [强制切分]" if seg.get("forced_split") else ""
            print(_c(speaker, f"  [{speaker}] {text}{tag}"))
            intr = intr_by_pos.get((msg_id, order))
            if intr:
                reason = intr.get("reason", "")
                rule = intr.get("rule_matched", "")
                by = intr.get("by", "?")
                detail = f" — {reason}" + (f"（规则: {rule}）" if rule else "")
                if debug:
                    lat = intr.get("judge_latency_ms", 0)
                    raw = intr.get("judge_raw_output", "")
                    detail += f"  [latency {lat:.0f}ms" + (f", raw: {raw[:60]}]" if raw else "]")
                print(f"  ⚡ {by} 打断 {speaker}{detail}")
        if m.get("interrupted"):
            print(f"  ↳ 发言被中断，丢弃 {m.get('dropped_segments', 0)} 段未说完")

    print("\n" + "=" * 64)
    if metrics:
        print(f"指标: 总打断 {metrics.get('total_interruptions', 0)}  |  "
              f"平均句/轮 {metrics.get('avg_segments_per_turn', 0):.1f}  |  "
              f"时长 {metrics.get('duration_seconds', 0):.1f}s")
    if debug:
        cfg = data.get("config", {})
        print(f"config: interrupt_frequency={cfg.get('interrupt_frequency')}  "
              f"judge_temperature={cfg.get('judge_temperature')}  "
              f"max_turns 相关={cfg.get('max_monologue_sentences')}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="重放 transcript JSON（调试 / 回看）")
    ap.add_argument("transcript", help="transcript JSON 路径")
    ap.add_argument("--debug", action="store_true", help="显示 judge 原始输出 / latency / config")
    args = ap.parse_args()
    return replay(args.transcript, debug=args.debug)


if __name__ == "__main__":
    sys.exit(main())
