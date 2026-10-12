"""Director agent: prompt -> Storyboard (one structured call).

The Director decides how many scenes the topic needs. The only limit it gets
is a hard cap: the configured maximum, lowered when the project budget could
not pay for that many scenes. ``Storyboard.fit_scene_count`` then enforces the
limits deterministically (merging scenes, never dropping narration).
"""

from __future__ import annotations

from collections.abc import Callable

from app.llm.client import LLM
from app.schemas.storyboard import Storyboard

from . import knowledge

# Measured averages (economy profile, see README showcase): planning ~$0.03,
# coding + occasional repair ~$0.03-0.05 per scene. Conservative on purpose.
EST_DIRECTOR_USD = 0.03
EST_SCENE_USD = 0.05


def scene_cap(max_scenes: int, budget_usd: float | None) -> int:
    """Most scenes the project can afford, never more than ``max_scenes``."""
    if budget_usd is None:
        return max_scenes
    affordable = int((budget_usd - EST_DIRECTOR_USD) // EST_SCENE_USD)
    return max(1, min(max_scenes, affordable))


def plan(llm: LLM, request: str, *, audience: str, max_scenes: int,
         budget_usd: float | None = None, log: Callable[[str], None] = print) -> Storyboard:
    cap = scene_cap(max_scenes, budget_usd)
    user = (
        f"Request: {request}\n"
        f"Audience: {audience}\n"
        f"Hard limit: at most {cap} scene(s). Choose the number the topic needs; usually fewer.\n"
        f"Technique tags to choose from: {', '.join(knowledge.all_techniques())}"
    )
    board = llm.structured("director", knowledge.prompt("director"), user, Storyboard)
    for note in board.fit_scene_count(cap):
        log(f"  storyboard: {note}")
    drop_unmatched_cues(board, log)
    return board.normalized()


def drop_unmatched_cues(board: Storyboard, log: Callable[[str], None] = lambda _: None) -> None:
    """A cue must quote its beat's narration, or it cannot be timed."""
    from manim_kit.align import find_phrase, tokenize

    for scene in board.scenes:
        for beat in scene.beats:
            words = tokenize(beat.narration)
            kept = [c for c in beat.cues if find_phrase(words, c.phrase) is not None]
            if len(kept) != len(beat.cues):
                log(f"  storyboard: dropped {len(beat.cues) - len(kept)} cue(s) not found in the narration")
            beat.cues = kept
