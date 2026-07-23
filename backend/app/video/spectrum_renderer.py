"""Spectrum video template — background + dark mask + bottom FFT bars + subtitles.

Second video template, coexists with the CD template (CD code is untouched).
numpy FFT per frame → bar heights; PIL composes each frame (background cover +
semi-transparent black mask + gradient bars + subtitle/title panes); frames are
JPEG-piped into ffmpeg so no on-disk frame sequence. ffmpeg on this build lacks
libass/libfreetype, so text comes from PIL ``text_pane`` PNGs (same trick as CD).

``render_spectrum`` is synchronous (PIL draw + subprocess pipe); the renderer
wraps it in ``asyncio.to_thread`` so the video job never blocks the event loop.
"""

from __future__ import annotations

import io
import json
import logging
import subprocess
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw

from app.video.renderer import VIDEO_PRESETS
from app.video.text_pane import render_text_pane

logger = logging.getLogger("opentalk.video.spectrum")

FONT_PATH = "/System/Library/Fonts/STHeiti Medium.ttc"
_TITLE_PANE_H = 110
_SUB_PANE_H = 150
_SUB_BOTTOM_MARGIN = 40
_BAR_AREA_H = 420
_DEFAULT_FPS = 15
_DEFAULT_N_BARS = 48
_DEFAULT_MASK_ALPHA = 0.55


def compute_spectrum(
    audio_path, fps: int = _DEFAULT_FPS, n_bars: int = _DEFAULT_N_BARS, window: int = 2048
) -> np.ndarray:
    """Return per-frame spectrum ``(n_frames, n_bars)``, normalized to [0, 1].

    Reads the wav with pydub, downmixes to mono / 22.05 kHz, then runs a
    Hann-windowed rFFT per frame (hop = sr//fps) and bins magnitudes into
    ``n_bars`` log-spaced frequency bands.
    """
    from pydub import AudioSegment

    seg = AudioSegment.from_wav(audio_path).set_channels(1).set_frame_rate(22050)
    samples = np.array(seg.get_array_of_samples(), dtype=np.float32)
    sr = seg.frame_rate
    hop = max(1, sr // fps)
    n_frames = max(1, len(samples) // hop)

    freqs = np.fft.rfftfreq(window, 1 / sr)
    f_min = max(20.0, float(freqs[1]))
    f_max = max(f_min * 2, float(freqs[-1]))
    bounds = np.logspace(np.log10(f_min), np.log10(f_max), n_bars + 1)
    bin_idx = np.clip(np.digitize(freqs, bounds) - 1, 0, n_bars - 1)
    win = np.hanning(window).astype(np.float32)

    spectrum = np.zeros((n_frames, n_bars), dtype=np.float32)
    for i in range(n_frames):
        start = i * hop
        chunk = samples[start : start + window]
        if len(chunk) < window:
            chunk = np.pad(chunk, (0, window - len(chunk)))
        mag = np.abs(np.fft.rfft(chunk * win))
        acc = np.zeros(n_bars, dtype=np.float32)
        np.add.at(acc, bin_idx, mag)
        spectrum[i] = acc
    mx = float(spectrum.max())
    if mx > 1e-9:
        spectrum /= mx
    return spectrum


def _cover_crop(img: Image.Image, w: int, h: int) -> Image.Image:
    img = img.convert("RGB")
    iw, ih = img.size
    scale = max(w / iw, h / ih)
    nw, nh = max(1, int(iw * scale)), max(1, int(ih * scale))
    img = img.resize((nw, nh))
    left = (nw - w) // 2
    top = (nh - h) // 2
    return img.crop((left, top, left + w, top + h))


def _composite_bg(bg_path, w: int, h: int, mask_alpha: float) -> Image.Image:
    """Background cover-cropped + darkened by mask_alpha (black overlay)."""
    bg = _cover_crop(Image.open(bg_path), w, h)
    black = Image.new("RGB", (w, h), (0, 0, 0))
    return Image.blend(bg, black, mask_alpha)


def _bar_color(b: int, n_bars: int) -> tuple[int, int, int]:
    """Cyan → purple gradient across the bar index."""
    t = b / max(1, n_bars - 1)
    return (int(180 * t), int(229 - 149 * t), int(255 - 35 * t))


def render_spectrum(
    audio_path,
    timeline_path,
    bg_path,
    title: str,
    size: str,
    out_path,
    *,
    fps: int = _DEFAULT_FPS,
    n_bars: int = _DEFAULT_N_BARS,
    mask_alpha: float = _DEFAULT_MASK_ALPHA,
    ffmpeg_bin: str = "ffmpeg",
):
    """Render one spectrum-template mp4 (synchronous). Returns the output Path.

    Raises ``ValueError`` for unknown size, ``RuntimeError`` if ffmpeg fails.
    """
    if size not in VIDEO_PRESETS:
        raise ValueError(f"unknown size {size!r}; expected one of {sorted(VIDEO_PRESETS)}")
    preset = VIDEO_PRESETS[size]
    w, h, font = preset["w"], preset["h"], preset["font"]

    spectrum = compute_spectrum(audio_path, fps=fps, n_bars=n_bars)
    n_frames = spectrum.shape[0]

    timeline = json.loads(Path(timeline_path).read_text(encoding="utf-8"))
    segments = timeline.get("segments", [])

    work = Path(out_path).parent
    work.mkdir(parents=True, exist_ok=True)
    bg_frame = _composite_bg(bg_path, w, h, mask_alpha)

    # Pre-render text panes once (PIL text_pane writes PNGs; reopen as RGBA).
    title_png = render_text_pane(title or "", w, _TITLE_PANE_H, font, FONT_PATH, work / "_sp_title.png")
    title_img = Image.open(title_png).convert("RGBA")
    sub_imgs: list[tuple[Image.Image, float, float]] = []
    for i, seg in enumerate(segments):
        text = (seg.get("text") or "").strip()
        if not text:
            continue
        p = render_text_pane(text, w, _SUB_PANE_H, font, FONT_PATH, work / f"_sp_sub_{i}.png")
        sub_imgs.append(
            (Image.open(p).convert("RGBA"), int(seg["start_ms"]) / 1000.0, int(seg["end_ms"]) / 1000.0)
        )

    bar_w = w // n_bars
    bar_bottom = h - _SUB_BOTTOM_MARGIN - _SUB_PANE_H  # bars sit above the subtitle band
    max_bar_h = _BAR_AREA_H
    sub_y = h - _SUB_PANE_H - _SUB_BOTTOM_MARGIN
    title_y = preset["title_y"]

    cmd = [
        ffmpeg_bin, "-y",
        "-f", "image2pipe", "-vcodec", "mjpeg", "-r", str(fps), "-i", "-",
        "-i", str(audio_path),
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-r", str(fps),
        "-c:a", "aac", "-b:a", "192k",
        "-shortest", str(out_path),
    ]
    logger.info("spectrum render start: size=%s frames=%d out=%s", size, n_frames, out_path)
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        for fi in range(n_frames):
            frame = bg_frame.copy()
            draw = ImageDraw.Draw(frame)
            row = spectrum[fi]
            for b in range(n_bars):
                bh = int(float(row[b]) * max_bar_h)
                if bh < 2:
                    continue
                x = b * bar_w
                y = bar_bottom - bh
                draw.rectangle([x, y, x + max(1, bar_w - 2), bar_bottom], fill=_bar_color(b, n_bars))
            # subtitle for the current time window
            t = fi / fps
            for simg, s, e in sub_imgs:
                if s <= t < e:
                    frame.paste(simg, (0, sub_y), simg)
                    break
            frame.paste(title_img, (0, title_y), title_img)
            buf = io.BytesIO()
            frame.save(buf, format="JPEG", quality=92)
            proc.stdin.write(buf.getvalue())
    finally:
        if proc.stdin is not None:
            proc.stdin.close()
    _stdout, stderr = proc.communicate()
    if proc.returncode != 0:
        tail = stderr.decode(errors="replace")[-2000:]
        raise RuntimeError(f"ffmpeg failed (rc={proc.returncode}): {tail}")
    logger.info("spectrum render done: %s", out_path)
    return Path(out_path)


__all__ = ["compute_spectrum", "render_spectrum"]
