"""端到端联调驱动器：连接本地后端服务，跑一次 host_guest 会话，收集事件并汇总。

前置：后端服务已启动（在 backend/ 下 `uvicorn app.main:app --port 8000`，会自动读 .env）。
用法：python scripts/run_session.py ["话题"] [--url ws://localhost:8000/ws/session] [--budget 90]
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections import Counter

try:
    import websockets  # type: ignore
except ImportError:  # pragma: no cover
    print("缺少 websockets 库，请: pip install websockets", file=sys.stderr)
    sys.exit(2)


DEFAULT_CONFIG = {
    "interrupt_frequency": 0.3,
    "candidate_rules": {
        "question_mark": True,
        "rhetorical_question": True,
        "topic_transition": True,
        "long_monologue": True,
        "keyword_trigger": False,
    },
    "judge_temperature": 0.9,
    "max_consecutive_interruptions": 2,
    "min_turn_sentences": 1,
    "max_monologue_sentences": 8,
    "cooldown_sentences": 2,
    "version": 1,
}


async def run(topic: str, url: str, budget: float, frequency: float = 0.3) -> int:
    sentences: list[tuple[str, str]] = []
    interruptions: list[dict] = []
    errors: list[dict] = []
    transcript_url: str | None = None

    config = dict(DEFAULT_CONFIG)
    config["interrupt_frequency"] = frequency

    async with websockets.connect(url) as ws:
        await ws.send(json.dumps({
            "type": "start_session",
            "topic": topic,
            "template": "host_guest",
            "config": config,
        }))
        print(f"▶ 话题: {topic}\n")
        deadline = asyncio.get_event_loop().time() + budget
        while True:
            remaining = deadline - asyncio.get_event_loop().time()
            if remaining <= 0:
                print("\n[budget] 达到时间预算，发 stop_session")
                try:
                    await ws.send(json.dumps({"type": "stop_session"}))
                except Exception:
                    pass
                break
            try:
                raw = await asyncio.wait_for(ws.recv(), timeout=min(remaining + 1, 30))
            except asyncio.TimeoutError:
                continue
            except websockets.ConnectionClosed:
                print("[连接关闭]")
                break
            msg = json.loads(raw)
            t = msg.get("type")
            if t == "sentence":
                sp, text = msg.get("speaker"), msg.get("text", "")
                sentences.append((sp, text))
                print(f"  [{sp}] {text}")
            elif t == "interruption":
                interruptions.append(msg)
                print(f"  ⚡ {msg.get('by')} 打断 {msg.get('target')} @seg{msg.get('at_segment')} — {msg.get('reason')}")
            elif t == "turn_started":
                print(f"  -- {msg.get('speaker')} ({msg.get('role')}) 发言 --")
            elif t == "error":
                errors.append(msg)
                print(f"  ❌ error {msg.get('code')}: {msg.get('message')}")
            elif t == "session_ended":
                transcript_url = msg.get("transcript_url")
                break

    print("\n" + "=" * 50)
    per_speaker = Counter(sp for sp, _ in sentences)
    print(f"汇总: 句子={len(sentences)}  打断={len(interruptions)}  错误={len(errors)}")
    print(f"各 speaker 句数: {dict(per_speaker)}")
    if transcript_url:
        print(f"transcript: {transcript_url}")
    return 0 if not errors else 1


def main() -> int:
    ap = argparse.ArgumentParser(description="OpenTalk 端到端会话驱动器")
    ap.add_argument("topic", nargs="?", default="人工智能会如何改变普通人的日常生活")
    ap.add_argument("--url", default="ws://localhost:8000/ws/session")
    ap.add_argument("--budget", type=float, default=90.0, help="会话时间预算（秒）")
    ap.add_argument("--frequency", type=float, default=0.3, help="interrupt_frequency 0-1（AC5 验证用）")
    args = ap.parse_args()
    return asyncio.run(run(args.topic, args.url, args.budget, args.frequency))


if __name__ == "__main__":
    sys.exit(main())
