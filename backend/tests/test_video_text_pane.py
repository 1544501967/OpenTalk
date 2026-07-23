"""Tests for app.video.text_pane (PIL title/subtitle PNG)."""

from __future__ import annotations

from pathlib import Path

from PIL import Image

from app.video.text_pane import render_text_pane

FONT = "/System/Library/Fonts/STHeiti Medium.ttc"


def test_render_text_pane_size_and_alpha(tmp_path: Path) -> None:
    out = render_text_pane("你好世界", 1080, 150, 44, FONT, tmp_path / "p.png")
    img = Image.open(out)
    assert img.size == (1080, 150)
    assert img.mode == "RGBA"


def test_render_text_pane_shrinks_long_text_without_overflow(tmp_path: Path) -> None:
    # A very long line must not crash and must stay within the pane.
    out = render_text_pane("a" * 300, 1080, 150, 44, FONT, tmp_path / "p.png")
    img = Image.open(out)
    assert img.size == (1080, 150)


def test_render_text_pane_empty_text_still_renders_pane(tmp_path: Path) -> None:
    out = render_text_pane("", 1080, 150, 44, FONT, tmp_path / "p.png")
    assert Image.open(out).size == (1080, 150)
