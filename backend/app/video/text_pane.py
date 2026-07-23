"""PIL text panes (title + subtitles) → PNG.

The homebrew ffmpeg build lacks libfreetype / libass, so the ``drawtext`` and
``subtitles`` filters are unavailable. We render text to transparent PNGs with
PIL (white fill + black stroke for readability over any background) and let
ffmpeg ``overlay`` them — overlay is a builtin filter and always available.

Each pane is sized to the video width; the renderer positions it (title near
the top, subtitles near the bottom) and gates subtitles with
``overlay:enable='between(t,start,end)'``.
"""

from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageDraw, ImageFont


def render_text_pane(
    text: str,
    pane_w: int,
    pane_h: int,
    font_size: int,
    font_path: str,
    out_path,
    *,
    stroke: int = 3,
    min_font_size: int = 14,
    side_padding: int = 80,
):
    """Render ``text`` centered on a transparent ``pane_w`` x ``pane_h`` PNG.

    White text with a black stroke. Font auto-shrinks until the text fits the
    pane width (minus side padding) so long lines never overflow.
    """
    img = Image.new("RGBA", (pane_w, pane_h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    text = (text or "").strip()
    fs = int(font_size)
    font = ImageFont.truetype(font_path, fs)
    if text:
        while font.getlength(text) > pane_w - side_padding and fs > min_font_size:
            fs -= 2
            font = ImageFont.truetype(font_path, fs)

    if text:
        tw = font.getlength(text)
        try:
            asc, desc = font.getmetrics()
            th = asc + desc
        except Exception:  # pragma: no cover - defensive
            th = fs
        x = (pane_w - tw) / 2
        y = (pane_h - th) / 2 - desc / 2
        draw.text(
            (x, y),
            text,
            font=font,
            fill=(255, 255, 255, 255),
            stroke_width=stroke,
            stroke_fill=(0, 0, 0, 255),
        )

    out = Path(out_path)
    img.save(out)
    return out


__all__ = ["render_text_pane"]
