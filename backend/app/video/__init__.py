"""Video rendering package: CD turntable + subtitles + title → mp4 (ffmpeg)."""

from app.video.renderer import VIDEO_PRESETS, render_video

__all__ = ["render_video", "VIDEO_PRESETS"]
