"""Tests for app.video.cd_frame (PIL CD static disc)."""

from __future__ import annotations

from pathlib import Path

from PIL import Image

from app.video.cd_frame import render_cd_static


def test_render_cd_static_size_and_alpha(tmp_path: Path) -> None:
    cover = tmp_path / "cover.png"
    Image.new("RGB", (200, 200), (10, 20, 30)).save(cover)
    out = render_cd_static(cover, 600, tmp_path / "cd.png")
    img = Image.open(out)
    assert img.size == (600, 600)
    assert img.mode == "RGBA"  # transparent corners (for rotate c=none)


def test_render_cd_static_handles_small_cover(tmp_path: Path) -> None:
    cover = tmp_path / "cover.png"
    Image.new("RGB", (50, 50), (200, 100, 50)).save(cover)
    out = render_cd_static(cover, 400, tmp_path / "cd.png")
    assert Image.open(out).size == (400, 400)
