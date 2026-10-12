"""Audio/visual sync metrics from a rendered scene's narration log.

``summarize`` is cheap and runs after every final render: how many word cues
the scene has, how they were timed, how many started late, how much silence
(dead air) the beats leave.

``avse`` is the evaluation metric (Audio-Visual Sync Error): for every cue,
the gap between the moment its animation actually started and the moment its
words are *really* heard, according to a reference alignment of the final
audio (Whisper forced alignment by default). It also reports the same error
for two counterfactuals measured in the same render:

- ``natural``: when the animation would have started with no cue at all
  (animations simply played in sequence), and
- ``scheduled``: when the scene's own timing model said the words are spoken.

Run it on renders made with different ``MANIMATION_ALIGN`` methods to compare
timing models (``scripts/sync_eval.py``).
"""

from __future__ import annotations

import statistics
from pathlib import Path
from typing import Any

from manim_kit import align as aligner


def summarize(sync: dict[str, Any] | None) -> dict[str, Any]:
    if not sync:
        return {}
    cues = [c for c in sync.get("cues", []) if "target_t" in c]
    late = [c["actual_t"] - c["target_t"] for c in cues]
    dead = [max(0.0, ln["end_t"] - ln["start_t"] - ln["speech_s"]) for ln in sync.get("lines", []) if "end_t" in ln]
    methods = sorted({ln.get("timing", "?") for ln in sync.get("lines", [])})
    return {"lines": len(sync.get("lines", [])), "cues": len(cues),
            "missing_cues": sum(1 for c in sync.get("cues", []) if c.get("error")),
            "timing": "/".join(methods) or "none", "late": sum(1 for x in late if x > 0.3),
            "max_late_s": round(max(late), 2) if late else 0.0,
            "dead_air_s": round(sum(d for d in dead if d > 0.5), 2)}


def _stats(errors: list[float]) -> dict[str, Any]:
    if not errors:
        return {"n": 0}
    abs_e = sorted(abs(e) for e in errors)
    p90 = abs_e[min(len(abs_e) - 1, int(round(0.9 * (len(abs_e) - 1))))]
    return {"n": len(errors), "mae_ms": round(1000 * statistics.fmean(abs_e)),
            "median_ms": round(1000 * statistics.median(abs_e)), "p90_ms": round(1000 * p90),
            "mean_signed_ms": round(1000 * statistics.fmean(errors)),
            "within_100ms": round(sum(e <= 0.1 for e in abs_e) / len(abs_e), 3),
            "within_250ms": round(sum(e <= 0.25 for e in abs_e) / len(abs_e), 3)}


REFERENCE_MODEL = "small.en"   # larger than the scheduling default (base.en), so whisper is not judged by itself


def avse(sync: dict[str, Any], reference: str = "whisper", model: str = REFERENCE_MODEL) -> dict[str, Any]:
    """Audio-Visual Sync Error of one scene against a reference alignment."""
    lines = {ln["index"]: ln for ln in sync.get("lines", [])}
    actual, natural, scheduled = [], [], []
    for cue in sync.get("cues", []):
        line = lines.get(cue.get("line"))
        if not line or "word_index" not in cue or not line.get("audio") or not Path(line["audio"]).exists():
            continue
        words, used = aligner.align(Path(line["audio"]), line["text"], line["speech_s"], method=reference,
                                    model=model)
        if cue["word_index"] >= len(words):
            continue
        truth = line["start_t"] + words[cue["word_index"]].start
        actual.append(cue["actual_t"] - truth)
        natural.append(cue["natural_t"] - truth)
        scheduled.append(cue["target_t"] - truth)
    series = {"actual": actual, "natural": natural, "scheduled": scheduled}
    return {"reference": f"{reference}:{model}" if reference == "whisper" else reference, **{k: _stats(v) for k, v in series.items()},
            "errors_s": {k: [round(e, 3) for e in v] for k, v in series.items()}}


def pool(results: list[dict[str, Any]], key: str = "actual") -> dict[str, Any]:
    """Combine per-scene ``avse`` results into one set of statistics."""
    return _stats([e for r in results for e in r.get("errors_s", {}).get(key, [])])
