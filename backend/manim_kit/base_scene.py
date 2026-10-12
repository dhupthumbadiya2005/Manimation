"""Base scene every generated scene subclasses.

- applies the active theme (background + default text colors)
- records layout after every animation (see ``layout_log``), plus the
  equations that morph into each other (for the math verifier)
- applies the deterministic layout repair the pipeline computed for this file
  (``layout_fix`` class attribute, see ``app.pipeline.layout_solver``)
- word-level sync: ``self.wait_until_word("tangent line")`` inside a voiceover
  block starts the next animation exactly when those words are spoken
- exposes ``with self.voiceover(text=...) as tracker:`` in every mode:
  * ``MANIMATION_TTS=deepgram`` -> narration with Deepgram Flux TTS; voice from
    ``MANIMATION_TTS_VOICE`` (default ``flux-priya-en``, Indian English female)
  * ``MANIMATION_TTS=gtts``  -> real narration via manim-voiceover + Google TTS
  * ``MANIMATION_TTS=silent`` (default) -> no audio; duration estimated from word
    count, so previews keep realistic pacing and render offline

Object ids: every mobject created by the scene code (not inside a running
animation, where updaters create throwaway copies every frame) gets a
sequential ``_mk_id``. The order is deterministic for a given file, so ids
match between the preview render that measured a layout problem and the
renders that apply its repair.
"""

from __future__ import annotations

import itertools
import os
from contextlib import contextmanager
from pathlib import Path

from manim import MarkupText, MathTex, Mobject, Scene, Tex, Text, config
from manim.animation.animation import Animation

from . import align
from .layout_log import snapshot_scene, tex_of, write_log
from .theme import load_active_theme

T = load_active_theme()

config.background_color = T.background
for _cls in (Text, MarkupText, MathTex, Tex):
    _cls.set_default(color=T.text)
if T.text_font:
    Text.set_default(font=T.text_font)
    MarkupText.set_default(font=T.text_font)

TTS_MODE = os.environ.get("MANIMATION_TTS", "silent")
# MANIMATION_SYNC=off: wait_until_word does not wait (baseline for the sync evaluation).
SYNC_ON = os.environ.get("MANIMATION_SYNC", "on") != "off"
WORDS_PER_SECOND = 2.5

_VoiceoverBase: type = Scene
if TTS_MODE != "silent":
    from manim_voiceover import VoiceoverScene as _VoiceoverBase  # noqa: F811


# ---- deterministic object ids + layout fixes ------------------------------------------

_ids = itertools.count(1)
_engine_depth = 0          # > 0 while play()/wait() run (updaters create throwaway mobjects)
_active_fix: dict[int, tuple[float, float, float]] = {}
_fixes_applied: list[int] = []

_orig_mobject_init = Mobject.__init__
_orig_copy = Mobject.copy
_orig_animate = Mobject.animate
_orig_animation_new = Animation.__new__


def _mobject_init(self, *args, **kwargs):
    _orig_mobject_init(self, *args, **kwargs)
    if _engine_depth == 0:
        self._mk_id = next(_ids)


def _copy(self):
    result = _orig_copy(self)
    if _engine_depth == 0:
        for m in result.get_family():
            m._mk_id = next(_ids)
            m._mk_fixed = False
    return result


def apply_fix(mob) -> None:
    """Apply this object's layout repair once, the first time it is used."""
    if not _active_fix or not isinstance(mob, Mobject) or getattr(mob, "_mk_fixed", False):
        return
    mob._mk_fixed = True
    fix = _active_fix.get(getattr(mob, "_mk_id", None))
    if fix is None:
        return
    dx, dy, s = fix
    if s != 1.0:
        mob.scale(s)
    if dx or dy:
        mob.shift([dx, dy, 0.0])
    _fixes_applied.append(mob._mk_id)


def _animate(self):
    apply_fix(self)
    return _orig_animate.fget(self)


def _animation_new(cls, mobject=None, *args, **kwargs):
    # Animations capture positions when they are built (TransformMatchingTex
    # copies parts in __init__), so repair the mobjects before that happens.
    apply_fix(mobject)
    for target in (*args[:1], kwargs.get("target_mobject")):
        apply_fix(target)
    return _orig_animation_new(cls, mobject, *args, **kwargs)


Mobject.__init__ = _mobject_init
Mobject.copy = _copy
Mobject.animate = property(_animate)
Animation.__new__ = staticmethod(_animation_new)


def estimate_speech_seconds(text: str) -> float:
    return max(1.0, len(text.split()) / WORDS_PER_SECOND)


class _SilentTracker:
    """Mirrors the parts of manim-voiceover's VoiceoverTracker that scenes use."""

    def __init__(self, scene: Scene, text: str):
        self.scene = scene
        self.text = text
        self.duration = estimate_speech_seconds(text)
        self.start_t = scene.renderer.time

    @property
    def end_t(self) -> float:
        return self.start_t + self.duration

    def get_remaining_duration(self, buff: float = 0.0) -> float:
        return max(self.end_t - self.scene.renderer.time + buff, 0.0)


class ThemedScene(Scene):
    """Themed scene without narration."""

    layout_fix: dict = {}    # {object id: (dx, dy, scale)}, written by the layout solver

    def setup(self):
        super().setup()
        self.camera.background_color = T.background
        self._layout_snapshots: list[dict] = []
        self._derivations: list[dict] = []
        self._sync_lines: list[dict] = []
        self._sync_cues: list[dict] = []
        _active_fix.clear()
        _active_fix.update({int(k): tuple(v) for k, v in self.layout_fix.items()})
        _fixes_applied.clear()

    def add(self, *mobjects):
        for m in mobjects:
            apply_fix(m)
        return super().add(*mobjects)

    def play(self, *args, **kwargs):
        global _engine_depth
        self._record_derivations(args)
        _engine_depth += 1
        try:
            super().play(*args, **kwargs)
        finally:
            _engine_depth -= 1
        self._layout_snapshots.append(snapshot_scene(self, len(self._layout_snapshots)))

    def wait(self, *args, **kwargs):
        global _engine_depth
        _engine_depth += 1
        try:
            return super().wait(*args, **kwargs)
        finally:
            _engine_depth -= 1

    def _record_derivations(self, animations) -> None:
        """Equation A morphing into equation B claims that B follows from A."""
        for anim in animations:
            name = type(anim).__name__
            if "Transform" not in name:
                continue
            removed = getattr(anim, "to_remove", None)   # TransformMatchingTex/Shapes
            src = removed[0] if removed else getattr(anim, "mobject", None)
            dst = getattr(anim, "to_add", None) or getattr(anim, "target_mobject", None)
            a, b = tex_of(src), tex_of(dst)
            if a and b and a != b:
                self._derivations.append({"t": round(float(self.renderer.time), 2), "kind": name,
                                          "from": a, "to": b})

    def tear_down(self):
        path = os.environ.get("MANIMATION_LAYOUT_LOG")
        if path:
            write_log(path, self._layout_snapshots, derivations=self._derivations,
                      sync={"lines": self._sync_lines, "cues": self._sync_cues,
                            "sync_on": SYNC_ON, "tts": TTS_MODE},
                      fixes_applied=sorted(set(_fixes_applied)))
        super().tear_down()


class ThemedVoiceoverScene(ThemedScene, _VoiceoverBase):
    """Themed scene with narration. Generated code should always use this."""

    def setup(self):
        super().setup()
        self._line = None
        if TTS_MODE == "deepgram":
            from .tts_deepgram import DEFAULT_VOICE, DeepgramService
            self.set_speech_service(DeepgramService(voice=os.environ.get("MANIMATION_TTS_VOICE") or DEFAULT_VOICE))
        elif TTS_MODE == "gtts":
            from manim_voiceover.services.gtts import GTTSService
            self.set_speech_service(GTTSService(lang="en", tld="com"))
        elif TTS_MODE != "silent":
            raise ValueError(f"Unknown MANIMATION_TTS mode {TTS_MODE!r}")

    # -- narration lines ---------------------------------------------------------

    def _open_line(self, tracker, text: str, audio: Path | None) -> None:
        words, method = align.align(audio, text, tracker.duration)
        self._line = {"index": len(self._sync_lines), "text": text, "start_t": round(float(tracker.start_t), 3),
                      "speech_s": round(float(tracker.duration), 3), "audio": str(audio) if audio else None,
                      "timing": method, "words": [[w.word, w.start, w.end] for w in words], "next_word": 0}
        self._sync_lines.append(self._line)

    def _close_line(self) -> None:
        if self._line is not None:
            self._line["end_t"] = round(float(self.renderer.time), 3)
            self._line.pop("next_word", None)
            self._line = None

    @contextmanager
    def voiceover(self, text: str = "", **kwargs):
        if TTS_MODE == "silent":
            tracker = _SilentTracker(self, text)
            self._open_line(tracker, text, None)
            try:
                yield tracker
                remaining = tracker.get_remaining_duration()
                if remaining > 0:
                    self.wait(remaining)
            finally:
                self._close_line()
            return
        with super().voiceover(text=text, **kwargs) as tracker:
            audio = Path(tracker.cache_dir) / tracker.data["final_audio"]
            self._open_line(tracker, text, audio)
            try:
                yield tracker
            except BaseException:
                self._close_line()
                raise
        self._close_line()

    def wait_until_word(self, phrase: str) -> None:
        """Wait until ``phrase`` (words copied from the current narration) is
        spoken, so the next ``play`` starts on it. Cues resolve in spoken order;
        if the moment already passed, nothing waits and the delay is logged."""
        line = self._line
        now = float(self.renderer.time)
        cue = {"line": line["index"] if line else None, "phrase": phrase, "natural_t": round(now, 3)}
        self._sync_cues.append(cue)
        if line is None:
            cue["error"] = "wait_until_word called outside a voiceover block"
            return
        idx = align.find_phrase([w[0] for w in line["words"]], phrase, line["next_word"])
        if idx is None:
            idx = align.find_phrase([w[0] for w in line["words"]], phrase)
        if idx is None:
            cue["error"] = f"'{phrase}' is not in the narration of this beat"
            return
        line["next_word"] = idx + 1
        target = line["start_t"] + line["words"][idx][1]
        cue.update(word_index=idx, target_t=round(target, 3))
        if SYNC_ON and target - now > 1 / config.frame_rate:
            self.wait(target - now)
        cue["actual_t"] = round(float(self.renderer.time), 3)
