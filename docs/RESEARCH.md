# Research notes: Verify, don't regenerate

Working title: **"Verify, Don't Regenerate: Deterministic Guardrails for Low-Cost, Synchronized and
Mathematically Correct Agentic Math Animations"**

This file describes what MANImation Studio adds beyond prior prompt-to-Manim systems, where each part lives in the
code, how it is measured, and the results measured so far. It is the starting point for the paper.

## Thesis

Existing LLM-to-Manim systems improve quality by spending more model calls: more agents, critics, vision-model
reviews and regeneration. We do the opposite. We move as much quality control as possible out of the LLM and into
deterministic checkers and solvers. They cost nothing per run, give the same result every time, and they also
measure quality. The LLM is called only for what is still wrong.

| Prior work | What it covers | What it leaves open (and what we add) |
|---|---|---|
| TheoremExplainAgent (2502.19400) | planner + coder, narrated long videos, TheoremExplainBench | layout errors remain; no sync or correctness check |
| Code2Video (2510.01174) | planner / coder / visual critic (VLM), MMMC, TeachQuiz | quality bought with VLM calls; layout repaired by the LLM |
| SGA (2607.18116) | deterministic geometric *detection* of layout conflicts | repair still done by LLM edits → we repair with a solver |
| ManimAgent (2606.30296) | memory of past fixes reused across tasks | memory is still read by the LLM on each call → we compile fixes into free rules |
| LLM2Manim (2604.05266) | human-in-the-loop, pedagogy, narration | no measured sync, no automatic math check |

## Contributions and where they live

### C1. Deterministic layout repair (layout solver)
- **Problem:** overlapping text and off-screen objects are the main remaining failure of LLM-written Manim
  (TheoremExplainAgent, Code2Video). Today they are fixed by asking the LLM again.
- **Method:** every mobject gets a deterministic id (`manim_kit/base_scene.py`). The preview render logs every
  object's bounding box after each animation (`manim_kit/layout_log.py`). From that log a quadratic program
  minimizes Σ wᵢ(dxᵢ² + dyᵢ²), subject to:
  - every object stays inside the frame in every snapshot;
  - every overlapping pair of texts is separated along the axis where they overlap least;
  - texts that are near each other but do not overlap stay apart.

  Objects larger than the frame are scaled down first. The solution is written into the scene file as a
  `layout_fix` attribute, and the scene applies it the first time each object is used. This is an edit to the
  file, never a rewrite. Code: `backend/app/pipeline/layout_solver.py`.
- **Measures:** layout problems found, the share fixed by the solver alone, Fixer calls avoided, and the cost
  difference with the solver on and off (`scripts/eval.py --no-solver`).
- **Side finding:** the original layout checker never saw `MathTex`. Containers have opacity 0 and only their
  parts are painted, so equation overlaps were invisible. This bug is now fixed.

### C2. Word-level audio/visual sync and the AVSE metric
- **Problem:** narrated explainers should show a thing at the moment it is named. Prior systems only make each
  beat's animation as long as its audio, and nobody measures sync.
- **Method:**
  - The Director adds **cues** to the storyboard: a phrase quoted from the narration plus the animation that
    starts on it.
  - The Coder writes `self.wait_until_word("tangent line")` before that animation.
  - Word timings come from the real narration audio (`manim_kit/align.py`), using one of three methods:
    - `estimate`: syllable-proportional, from the text only;
    - `energy`: from speech and pause segments detected in the signal;
    - `whisper`: forced alignment with faster-whisper, matched back to the script words.
  - Cue lateness and dead air are checked deterministically. A cue that is late by more than 1 s goes to the
    Fixer.
- **Metric, AVSE (Audio-Visual Sync Error):** for each cue, |animation start − moment the words are heard|. The
  moment the words are heard comes from a reference Whisper alignment using a *larger* model than the one used for
  scheduling. Code: `backend/app/pipeline/sync_metrics.py`, benchmark `backend/scripts/sync_eval.py`.

### C3. Math verifier for what is shown on screen
- **Problem:** a video can render perfectly and still teach something wrong. Prior systems check that code runs and
  that it looks good, but not that the mathematics is correct.
- **Method:** the render log records the full TeX of every equation shown, and every equation that morphs into the
  next (`TransformMatchingTex`, `equation_chain`). `backend/app/pipeline/math_verify.py` then checks:
  - **numeric statements**, evaluated with SymPy, with a tolerance that follows the precision written on screen;
  - **calculus identities**, checked at random points;
  - **derivation steps**: equivalent, or one-directional (for example a lost root), or not following from the
    previous step. Equivalence is decided by solution sets, proportionality, or substitution.

  TeX it cannot parse counts as *unverified*, never as an error, so false positives stay rare. Hard errors go to
  the Fixer.
- **Measure:** fault-injection benchmark `backend/scripts/math_eval.py`: false-positive rate on correct items,
  detection rate on injected mistakes, and coverage.

### C4. Fix-to-rule learning
- **Problem:** the same API mistakes come back again and again (for example `x_min=` on `Axes`, `size=` on `Text`,
  ManimGL names), and each one costs an LLM repair.
- **Method:** every successful Fixer edit is logged. Edits with a generalizable shape (rename a name or attribute,
  drop or rename a keyword) become candidate rules. A candidate becomes a rule once ≥ 2 different scenes needed the
  same repair, **and** it passes a safety check against the installed Manim: the old name or keyword must really be
  invalid and the new one must really exist. The validator applies the rules for free before any render. Code:
  `backend/app/pipeline/rules.py`.
- **Measure:** learning curve over a stream of prompts with a shared rule store. Track Fixer calls per scene and
  cost per video as rules accumulate, compared with `--no-rules`.

### C5. Automatic scene planning
A *scene* is one step of the explanation with its own picture: one Manim file, with the screen cleared between
scenes. The Director chooses the number of scenes and states its reason in `scene_rationale`. A deterministic pass
(`Storyboard.fit_scene_count`) then merges scenes that are too short and enforces a cap derived from the budget.
No narration is ever dropped. The user no longer picks a number. Measure: scenes per video, and cost per video
compared with a fixed count.

## Results so far (free, measured 2026-10-10)

These are preliminary: the samples are small and the measurements were made on the development machine.

**Math verifier (fault injection, `scripts/math_eval.py`):** 60 correct items (35 statements, 25 derivation steps)
and 95 injected mistakes.

| | Correct items flagged (false positives) | Mistakes caught (of checkable) | Mistakes caught (of all) | Coverage |
|---|---|---|---|---|
| Statements | 0 / 34 | 97.7 % | 77.8 % | 97 % correct, 80 % mutated |
| Derivation steps | 0 / 24 | 100 % | 100 % | 96 % / 100 % |
| All | **0 %** | **98.8 %** | **87.4 %** | 96.7 % / 88.4 % |

Missed cases are identities in a single variable (for example `x^3 · x^2 = x^3`), which the verifier cannot tell
apart from equations to be solved, and one mutation (`1^2 → 1^4`) that does not actually change the math.

**Narration sync (`scripts/sync_eval.py`):** 6 cookbook scenes, 12 cues, gTTS narration, reference Whisper
`small.en`.

| Timing of cue animations | MAE | Median | p90 | ≤ 100 ms | ≤ 250 ms |
|---|---|---|---|---|---|
| none (animations in sequence) | 793 ms | 384 ms | 1820 ms | 0 % | 8 % |
| estimate (text only) | 334 ms | 190 ms | 913 ms | 33 % | 50 % |
| energy (audio signal) | 156 ms | 120 ms | 300 ms | 42 % | 67 % |
| whisper (forced alignment) | **137 ms** | **100 ms** | **260 ms** | **58 %** | **83 %** |

Part of the remaining error is frame quantization at 15 fps (67 ms) and disagreement between the two Whisper
models. Some cues are late because the animation before them runs past the word. The Fixer can see and repair that
case (`cue_late`).

**Layout solver:** on a scene with two overlapping labels and an equation off the right edge, a single solve
(< 0.1 s) followed by one re-render removed all 3 violations. No LLM call was made (see
`tests/test_guardrails.py::test_pipeline_check_repairs_layout_for_free`).

## Experiments still to run (need API credits)

1. **Main table:** run `scripts/eval.py` on 30–50 prompts. For comparability, use TheoremExplainBench or MMMC
   topics. Report render success, first-try rate, Fixer turns per scene, layout problems found / fixed for free,
   math errors left, and $ per video.
2. **Ablations:** run the same prompts with `--no-solver`, `--no-math`, and `--no-rules`. Each run shows what one
   guardrail saves or catches.
3. **Learning curve:** run three batches with one shared `--rules-dir`. Plot Fixer calls per scene and cost per
   video against batch number.
4. **Sync at scale:** run `scripts/sync_eval.py --project <dir>` over the generated projects; they have many more
   cues. Optionally repeat with `--tts deepgram`.
5. **Small human study:** 15–30 students rate clarity, correctness and sync, comparing the guardrails on and off.
   Optionally, a short quiz in the spirit of TeachQuiz.
6. **Baselines:** a single-shot LLM with no agents, and our pipeline with everything off. Ideally, also run one open
   model through the same pipeline so the results are reproducible.

## Limitations to state honestly

- Object ids depend on creation order. A layout fix becomes stale when the code changes; it is detected and
  re-solved. Objects redrawn by updaters cannot be moved by the solver.
- The math verifier checks only what it can parse. Physics with units, set notation and prose stay unverified.
  Coverage is reported for that reason.
- Sync accuracy is limited by frame rate and by the reference aligner. The reference itself should be validated on
  a hand-annotated subset.
- All LLM results depend on the Claude models used.
