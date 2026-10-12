"""Storyboard contract between the Director and the Coder.

Kept deliberately compact: every field here is output tokens the Director pays
for. Schema rules for structured outputs: no dicts (``additionalProperties``
must be false), no numeric/length constraints.

Vocabulary
- **Scene**: one self-contained step of the explanation with its own visual
  stage. It is coded, rendered, repaired and revised as one Manim file, and
  the stage is cleared between scenes. A new scene starts when the picture on
  screen changes completely (new diagram, new axes, new setting).
- **Beat**: one narrated sentence or two plus what changes on screen while it
  is spoken; one ``with self.voiceover(...)`` block in the code.
- **Cue**: a word or short phrase of a beat's narration at which a specific
  animation must start (word-level audio/visual sync).

The Director chooses how many scenes a topic needs (``scene_rationale`` says
why); ``fit_scene_count`` then enforces the hard limits deterministically.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel

Role = Literal["text", "muted", "primary", "secondary", "highlight", "accent", "gold", "teal", "purple"]
ZoneName = Literal["FULL", "TOP", "BOTTOM", "CENTER", "LEFT", "RIGHT"]


class SymbolColor(BaseModel):
    symbol: str          # exact TeX of the symbol, e.g. "x", "f(x)", "\\theta"
    role: Role


class PlannedObject(BaseModel):
    id: str
    kind: str            # MathTex, Text, Axes, NumberPlane, Graph, Polygon, Dot, Arrow, ...
    content: str         # TeX / text / short description of the geometry
    zone: ZoneName
    color_role: Role


class Cue(BaseModel):
    phrase: str          # words copied exactly from the beat's narration, e.g. "tangent line"
    action: str          # the animation that starts on those words, e.g. "Create the tangent line"


class Beat(BaseModel):
    narration: str       # spoken sentence(s) for this beat
    visual: str          # what appears and how it animates, in order
    objects: list[PlannedObject]
    cues: list[Cue] = []


class ScenePlan(BaseModel):
    id: str
    title: str
    goal: str
    techniques: list[str]
    beats: list[Beat]


class Storyboard(BaseModel):
    title: str
    summary: str
    scene_rationale: str = ""   # why this many scenes (one sentence)
    symbol_colors: list[SymbolColor]
    scenes: list[ScenePlan]

    def normalized(self) -> "Storyboard":
        """Stable scene ids/class names regardless of what the model wrote."""
        for i, scene in enumerate(self.scenes, start=1):
            scene.id = f"scene_{i:02d}"
        return self

    def fit_scene_count(self, max_scenes: int, min_beats: int = 2) -> list[str]:
        """Enforce the scene limits without another LLM call; returns notes on
        what changed. A scene with fewer than ``min_beats`` beats is merged into
        its neighbour (too short to be its own step), and scenes beyond
        ``max_scenes`` are merged into the last kept one, so no narration is lost."""
        notes = []
        i = 0
        while len(self.scenes) > 1 and i < len(self.scenes):
            scene = self.scenes[i]
            if len(scene.beats) >= min_beats:
                i += 1
                continue
            into = self.scenes[i - 1] if i > 0 else self.scenes[i + 1]
            if i > 0:
                into.beats.extend(scene.beats)
            else:
                into.beats[:0] = scene.beats
            into.techniques = sorted(set(into.techniques) | set(scene.techniques))
            notes.append(f"merged one-beat scene '{scene.title}' into '{into.title}'")
            del self.scenes[i]
        while len(self.scenes) > max_scenes:
            extra = self.scenes.pop()
            last = self.scenes[-1]
            last.beats.extend(extra.beats)
            last.techniques = sorted(set(last.techniques) | set(extra.techniques))
            notes.append(f"merged '{extra.title}' into '{last.title}' (limit {max_scenes} scenes)")
        return notes

    def symbol_roles(self) -> dict[str, str]:
        return {s.symbol: s.role for s in self.symbol_colors}


def scene_class_name(scene_id: str) -> str:
    return "Scene" + scene_id.split("_")[-1]
