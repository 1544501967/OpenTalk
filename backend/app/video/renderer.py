"""ffmpeg video renderer: CD turntable + subtitles + title + audio → mp4.

Pipeline (all builtin ffmpeg filters — the homebrew build has no
libfreetype/libass, so no drawtext/subtitles):
  cover.png (PIL cd_frame) → ``rotate`` (spins over time) → ``overlay`` on a
  dark background; title/subtitle text is rendered to PNGs by PIL
  (text_pane) and ``overlay``-ed — subtitles gated by
  ``enable='between(t,start,end)'``. The session's TTS wav is the audio track.

Async: ffmpeg runs via ``asyncio.create_subprocess_exec``.
"""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path

from app.video.cd_frame import render_cd_static
from app.video.text_pane import render_text_pane

logger = logging.getLogger("opentalk.video.renderer")

# macOS system Chinese font (used by PIL, not ffmpeg).
FONT_PATH = "/System/Library/Fonts/STHeiti Medium.ttc"

# Per-size layout: video dims + CD diameter + base font size + title Y.
VIDEO_PRESETS: dict[str, dict[str, int]] = {
    "9:16": {"w": 1080, "h": 1920, "cd": 820, "font": 44, "title_y": 80},
    "1:1": {"w": 1080, "h": 1080, "cd": 700, "font": 44, "title_y": 50},
    "16:9": {"w": 1920, "h": 1080, "cd": 620, "font": 48, "title_y": 40},
}

_TITLE_PANE_H = 110
_SUB_PANE_H = 150
_SUB_BOTTOM_MARGIN = 60


async def render_video(
    audio_path,
    timeline_path,
    cover_path,
    title: str,
    size: str,
    out_path,
    *,
    template: str = "cd",
    spin_seconds: float = 6.0,
    ffmpeg_bin: str = "ffmpeg",
):
    """Render one mp4. Returns the output ``Path``.

    Raises ``RuntimeError`` if ffmpeg exits non-zero (stderr tail included).
    """
    if size not in VIDEO_PRESETS:
        raise ValueError(f"unknown size {size!r}; expected one of {sorted(VIDEO_PRESETS)}")
    if template == "spectrum":
        # Second template: background + mask + FFT bars (CD path untouched).
        # Imported lazily so spectrum_renderer can import VIDEO_PRESETS from us.
        from app.video.spectrum_renderer import render_spectrum

        return await asyncio.to_thread(
            render_spectrum,
            audio_path, timeline_path, cover_path, title, size, out_path,
            ffmpeg_bin=ffmpeg_bin,
        )
    if template != "cd":
        raise ValueError(f"unknown template {template!r}; expected 'cd' or 'spectrum'")
    preset = VIDEO_PRESETS[size]
    w, h, cd = preset["w"], preset["h"], preset["cd"]
    cdx = (w - cd) // 2
    cdy = (h - cd) // 2 - (h // 6 if size == "9:16" else 0)
    font = preset["font"]
    title_y = preset["title_y"]
    sub_y = h - _SUB_PANE_H - _SUB_BOTTOM_MARGIN

    timeline = json.loads(Path(timeline_path).read_text(encoding="utf-8"))
    segments = timeline.get("segments", [])
    duration_s = (timeline.get("total_duration_ms") or 0) / 1000.0

    work = Path(out_path).parent
    work.mkdir(parents=True, exist_ok=True)

    # PIL assets: CD disc + title pane + one subtitle pane per segment.
    cd_png = work / "_cd.png"
    title_png = work / "_title.png"
    render_cd_static(cover_path, cd, cd_png)
    render_text_pane(title or "", w, _TITLE_PANE_H, font, FONT_PATH, title_png)
    sub_panes: list[tuple[Path, float, float]] = []
    for i, seg in enumerate(segments):
        text = (seg.get("text") or "").strip()
        if not text:
            continue
        pane = work / f"_sub_{i}.png"
        render_text_pane(text, w, _SUB_PANE_H, font, FONT_PATH, pane)
        sub_panes.append(
            (pane, int(seg["start_ms"]) / 1000.0, int(seg["end_ms"]) / 1000.0)
        )

    # ffmpeg inputs: 0=cd.png, 1=audio, 2=title.png, 3..=sub_*.png
    inputs = [
        "-loop", "1", "-i", str(cd_png),
        "-i", str(audio_path),
        "-loop", "1", "-i", str(title_png),
    ]
    for pane, _s, _e in sub_panes:
        inputs += ["-loop", "1", "-i", str(pane)]

    # filter_complex: rotate cd → overlay dark bg → overlay title → overlay subs.
    chains = [
        f"[0:v]scale={cd}:{cd},rotate='2*PI*t/{spin_seconds}':"
        f"ow=rotw(iw):oh=roth(ih):c=none[cdspin]",
        f"color=c=black:s={w}x{h}[bg]",
        f"[bg][cdspin]overlay={cdx}:{cdy}[cd]",
        f"[2:v]scale={w}:{_TITLE_PANE_H}[title];"
        f"[cd][title]overlay=0:{title_y}[vt]",
    ]
    prev = "vt"
    for idx, (_pane, start_s, end_s) in enumerate(sub_panes):
        in_idx = 3 + idx
        is_last = idx == len(sub_panes) - 1
        out_label = "vdone" if is_last else f"vt{idx}"
        chains.append(
            f"[{in_idx}:v]scale={w}:{_SUB_PANE_H}[s{idx}];"
            f"[{prev}][s{idx}]overlay=0:{sub_y}:"
            f"enable='between(t,{start_s:.3f},{end_s:.3f})'[{out_label}]"
        )
        prev = out_label
    final_label = prev  # "vdone" if subs else "vt"
    filter_complex = ";".join(chains)

    args = [
        ffmpeg_bin, "-y",
        *inputs,
        "-filter_complex", filter_complex,
        "-map", f"[{final_label}]", "-map", "1:a",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-r", "30",
        "-c:a", "aac", "-b:a", "192k",
    ]
    if duration_s > 0:
        args += ["-t", f"{duration_s:.3f}"]
    args += ["-shortest", str(out_path)]

    logger.info("video render start: size=%s segs=%d out=%s", size, len(sub_panes), out_path)
    proc = await asyncio.create_subprocess_exec(
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    _stdout, stderr = await proc.communicate()
    if proc.returncode != 0:
        tail = stderr.decode(errors="replace")[-2000:]
        raise RuntimeError(f"ffmpeg failed (rc={proc.returncode}): {tail}")
    logger.info("video render done: %s", out_path)
    return Path(out_path)


__all__ = ["VIDEO_PRESETS", "render_video"]
