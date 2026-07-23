"""CD turntable static frame (PIL) — the rotating disc composited by ffmpeg.

Draws one square PNG: dark disc + cover art circularly cropped + center hole.
ffmpeg's ``rotate`` filter spins this single frame over time; PIL handles the
precise circular crop / disc / hole geometry that would be painful in a pure
ffmpeg filter chain. Output is RGBA so ffmpeg's ``rotate c=none`` keeps the
square corners transparent when the disc spins.
"""

from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageDraw


def render_cd_static(cover_path, cd_size: int, out_path) -> Path:
    """Render a square CD PNG (disc + circular cover + center hole).

    Parameters
    ----------
    cover_path:
        User-uploaded cover image (any size; resized + circularly cropped).
    cd_size:
        Square canvas edge length in pixels (the disc fills it).
    out_path:
        Where to write the PNG.
    """
    cd = int(cd_size)
    img = Image.new("RGBA", (cd, cd), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    cx = cy = cd / 2

    # Dark disc — fills the full canvas circle.
    draw.ellipse((0, 0, cd - 1, cd - 1), fill=(22, 22, 22, 255))

    # Cover art, circularly cropped, centered (leaves a thin dark rim).
    cover_r = int(cd / 2 * 0.82)
    cover = Image.open(cover_path).convert("RGBA").resize((cover_r * 2, cover_r * 2))
    mask = Image.new("L", (cover_r * 2, cover_r * 2), 0)
    ImageDraw.Draw(mask).ellipse(
        (0, 0, cover_r * 2 - 1, cover_r * 2 - 1), fill=255
    )
    img.paste(cover, (int(cx - cover_r), int(cy - cover_r)), mask)

    # Center hole.
    hole_r = max(3, int(cd * 0.035))
    draw.ellipse(
        (cx - hole_r, cy - hole_r, cx + hole_r, cy + hole_r),
        fill=(70, 70, 70, 255),
    )

    out = Path(out_path)
    img.save(out)
    return out


__all__ = ["render_cd_static"]
