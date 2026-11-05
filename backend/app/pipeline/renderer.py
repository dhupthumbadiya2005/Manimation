"""Render one scene file in a separate process (timeout, scratch media dir) and
collect the video path, a trimmed error, and the scene log: layout, sync and
math violations. Violations are ``hard`` (sent to the Fixer) or ``soft``
(reported and measured only)."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

from app.config import BACKEND_DIR

QUALITY_FLAGS = {"low": "-ql", "medium": "-qm", "high": "-qh"}
ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
MAX_ERROR_CHARS = 2500


@dataclass
class RenderResult:
    ok: bool
    seconds: float
    video: Path | None = None
    error: str = ""
    violations: list[dict] = field(default_factory=list)
    log: dict = field(default_factory=dict)        # the scene's layout.json
    math: dict = field(default_factory=dict)       # math verifier summary

    @property
    def hard(self) -> list[dict]:
        return [v for v in self.violations if v.get("severity", "hard") == "hard"]

    def feedback(self) -> str:
        """Compact text for the Fixer: the error, else the problems found."""
        if not self.ok:
            return f"Render failed:\n{self.error}"
        if self.hard:
            lines = [f"- [{v['type']}] at t={v['first_t']}s: {v['detail']}" for v in self.hard]
            return "Rendered, but the checks found problems:\n" + "\n".join(lines)
        return "OK: rendered with no errors, no layout, sync or math problems."

    @property
    def clean(self) -> bool:
        return self.ok and not self.hard


LOG_NOISE = re.compile(r"^\s*(INFO|DEBUG)\s|partial_movie_files|Caching disabled|^\s+'?/.*\.mp4'?$|^\s+[\w/.-]+/media/")


def _trim_error(text: str, scene_file: Path) -> str:
    text = ANSI.sub("", text)
    # Manim's INFO log (and the path lines it wraps onto) would push the actual
    # exception out of the kept tail, leaving the Fixer to guess.
    lines = [ln.rstrip() for ln in text.splitlines() if ln.strip() and not LOG_NOISE.search(ln)]
    # Keep the tail (exception + the frames closest to it); that is what matters.
    tail = "\n".join(lines[-45:])
    tail = tail.replace(str(scene_file.parent) + os.sep, "")
    return tail[-MAX_ERROR_CHARS:]


def render_scene(scene_file: Path, class_name: str, out_dir: Path, *, quality: str = "low",
                 tts: str = "silent", voice: str | None = None, narration_bank: Path | None = None,
                 theme: str = "3b1b",
                 symbol_colors_file: Path | None = None, timeout: int = 240,
                 verify_math: bool = True, align: str | None = None, sync: bool = True) -> RenderResult:
    out_dir.mkdir(parents=True, exist_ok=True)
    layout_path = out_dir / f"{scene_file.stem}.layout.json"
    layout_path.unlink(missing_ok=True)
    env = {
        **os.environ,
        "PYTHONPATH": str(BACKEND_DIR),
        "MANIMATION_TTS": tts,
        "MANIMATION_THEME": theme,
        "MANIMATION_LAYOUT_LOG": str(layout_path),
        "COLUMNS": "120",
    }
    if voice:
        env["MANIMATION_TTS_VOICE"] = voice
    if align:
        env["MANIMATION_ALIGN"] = align
    env["MANIMATION_SYNC"] = "on" if sync else "off"
    if narration_bank:
        env["MANIMATION_NARRATION_BANK"] = str(narration_bank)
    else:
        env.pop("MANIMATION_NARRATION_BANK", None)
    if symbol_colors_file:
        env["MANIMATION_SYMBOL_COLORS"] = str(symbol_colors_file)
    else:
        env.pop("MANIMATION_SYMBOL_COLORS", None)

    media = out_dir / "media"
    cmd = [sys.executable, "-m", "manim", "render", QUALITY_FLAGS[quality], "--disable_caching",
           "--progress_bar", "none", "--media_dir", str(media), str(scene_file), class_name]
    start = time.monotonic()
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=timeout,
                              cwd=out_dir)
    except subprocess.TimeoutExpired:
        return RenderResult(False, float(timeout),
                            error=f"Render timed out after {timeout}s. The scene is too long or an "
                                  f"updater/loop never finishes; shorten run_times or simplify.")
    seconds = round(time.monotonic() - start, 1)
    if proc.returncode != 0:
        # stdout (progress log) first, stderr (the traceback) last: the tail is what is kept.
        return RenderResult(False, seconds, error=_trim_error(proc.stdout + "\n" + proc.stderr, scene_file))

    videos = [p for p in media.rglob(f"{class_name}.mp4") if "partial_movie_files" not in p.parts]
    video = max(videos, key=lambda p: p.stat().st_mtime) if videos else None
    log = json.loads(layout_path.read_text()) if layout_path.exists() else {}
    violations = list(log.get("violations", []))
    if video is None:
        return RenderResult(False, seconds, error="Render finished but produced no video "
                                                  "(did construct() play any animation?).")
    math = {}
    if verify_math and log:
        from .math_verify import verify_log
        report = verify_log(log)
        violations += report.errors
        math = report.summary()
    return RenderResult(True, seconds, video=video, violations=violations, log=log, math=math)
