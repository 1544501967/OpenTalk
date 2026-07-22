"""涌现性度量：对多份同 topic transcript 计算文本差异。

计划 §2.1 AC1：同 topic 同 config 多次运行，两两 diff（1 - Levenshtein ratio）
平均差异 > 0.30 视为涌现性达标（即多次运行产出足够不同的对话）。

用法：
    python scripts/emergence_metric.py transcripts/sess_xxx.json transcripts/sess_yyy.json transcripts/sess_zzz.json
"""
from __future__ import annotations

import argparse
import json
import sys
from difflib import SequenceMatcher
from pathlib import Path


def transcript_text(path: str | Path) -> str:
    """提取 transcript 的发言纯文本（speaker: content 逐行）。"""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    lines: list[str] = []
    for msg in data.get("messages", []):
        lines.append(f"{msg.get('speaker')}: {msg.get('content', '')}")
    return "\n".join(lines)


def similarity(a: str, b: str) -> float:
    """SequenceMatcher ratio：1.0 = 完全相同，0.0 = 完全不同。"""
    return SequenceMatcher(None, a, b).ratio()


def main() -> int:
    ap = argparse.ArgumentParser(description="涌现性差异度量（AC1）")
    ap.add_argument("transcripts", nargs="+", help="transcript JSON 路径（>=2 份）")
    args = ap.parse_args()

    if len(args.transcripts) < 2:
        print("需要至少 2 份 transcript 才能比较", file=sys.stderr)
        return 2

    texts = [transcript_text(p) for p in args.transcripts]
    n = len(texts)
    print(f"对 {n} 份 transcript 做两两 diff（相似 1.0=完全相同 / 差异 1.0=完全不同）\n")

    pair_diffs: list[float] = []
    for i in range(n):
        for j in range(i + 1, n):
            sim = similarity(texts[i], texts[j])
            diff = 1.0 - sim
            pair_diffs.append(diff)
            print(f"  [{i}] {Path(args.transcripts[i]).name}")
            print(f"  vs [{j}] {Path(args.transcripts[j]).name}")
            print(f"      相似={sim:.3f}  差异={diff:.3f}\n")

    avg = sum(pair_diffs) / len(pair_diffs)
    verdict = "✅ 达标（平均差异 > 0.30，涌现性可见）" if avg > 0.30 else "⚠️ 未达标（平均差异 <= 0.30，多次运行过于相似——考虑提高 judge/agent temperature 或检查随机性）"
    print(f"平均差异: {avg:.3f}  -> {verdict}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
