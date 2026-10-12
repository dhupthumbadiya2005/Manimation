"""Audio/visual sync evaluation (AVSE). Free with gTTS; no LLM calls.

Renders scenes that use word cues (``self.wait_until_word``) with real
narration under each timing condition, then measures for every cue how far
the animation start is from the moment its words are heard, against a
reference Whisper alignment with a larger model than the one used for
scheduling:

- ``none``      cues ignored: animations just play in sequence (no sync)
- ``estimate``  words spread over the audio duration by syllables (text only)
- ``energy``    words spread over the speech found in the signal
- ``whisper``   forced alignment of the actual audio (faster-whisper)

    uv run --extra align python scripts/sync_eval.py                       # cookbook scenes with cues
    uv run --extra align python scripts/sync_eval.py --project ../data/projects/<id>
    uv run --extra align python scripts/sync_eval.py --tts deepgram        # uses Deepgram credits
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.config import KNOWLEDGE_DIR, settings  # noqa: E402
from app.pipeline.renderer import render_scene  # noqa: E402
from app.pipeline.sync_metrics import REFERENCE_MODEL, avse, pool  # noqa: E402

CONDITIONS = ("none", "estimate", "energy", "whisper")
CLASS = re.compile(r"^class (\w+)\(ThemedVoiceoverScene\)", re.MULTILINE)


def scenes_with_cues(paths: list[Path]) -> list[tuple[Path, str]]:
    out = []
    for p in paths:
        code = p.read_text()
        m = CLASS.search(code)
        if m and "wait_until_word(" in code:
            out.append((p, m.group(1)))
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--project", type=Path, action="append", help="project folder(s) with generated scenes")
    ap.add_argument("--tts", default="gtts", choices=["gtts", "deepgram"])
    ap.add_argument("--conditions", default=",".join(CONDITIONS))
    ap.add_argument("--reference-model", default=REFERENCE_MODEL)
    ap.add_argument("--quality", default="low", choices=["low", "medium", "high"])
    ap.add_argument("--out", type=Path)
    args = ap.parse_args()

    files = []
    for project in args.project or []:
        files += sorted((project / "scenes").glob("scene_*.py"))
    if not args.project:
        files = sorted((KNOWLEDGE_DIR / "cookbook").glob("*.py"))
    scenes = scenes_with_cues(files)
    if not scenes:
        print("No scenes with wait_until_word cues found.")
        return 1
    out_root = settings.data_dir / "eval" / f"sync-{time.strftime('%Y%m%d-%H%M%S')}"
    results: dict[str, list[dict]] = {}
    for condition in args.conditions.split(","):
        for path, cls in scenes:
            r = render_scene(path.resolve(), cls, out_root / condition / path.stem, quality=args.quality,
                             tts=args.tts, voice=settings.tts_voice if args.tts == "deepgram" else None,
                             verify_math=False, align="estimate" if condition == "none" else condition,
                             sync=condition != "none")
            if not r.ok:
                print(f"  {condition} {path.name}: render failed\n{r.error[-400:]}")
                continue
            res = avse(r.log.get("sync", {}), model=args.reference_model)
            res["scene"] = str(path)
            results.setdefault(condition, []).append(res)
            print(f"  {condition:9} {path.stem:28} MAE {res['actual'].get('mae_ms', '-')} ms "
                  f"({res['actual'].get('n', 0)} cue(s))")

    summary = {c: pool(rs) for c, rs in results.items()}
    print(f"\nAVSE (reference: whisper {args.reference_model}, narration: {args.tts})")
    print(f"{'condition':10} {'cues':>5} {'MAE ms':>7} {'median':>7} {'p90':>6} {'signed':>7} {'<=100ms':>8} {'<=250ms':>8}")
    for c, s in summary.items():
        if s.get("n"):
            print(f"{c:10} {s['n']:>5} {s['mae_ms']:>7} {s['median_ms']:>7} {s['p90_ms']:>6} "
                  f"{s['mean_signed_ms']:>7} {s['within_100ms']:>8.0%} {s['within_250ms']:>8.0%}")
    out = args.out or out_root / "sync_report.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({"summary": summary, "scenes": results, "tts": args.tts,
                               "reference_model": args.reference_model}, indent=1))
    print(f"report: {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
