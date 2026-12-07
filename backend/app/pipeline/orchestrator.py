"""Runs the pipeline: Director -> (Coder -> Validator -> Renderer -> Fixer) per
scene -> final render with narration -> Assembler.

Steps are separate so the web app can pause between them (storyboard review):
``plan`` -> ``build``; ``revise_scene`` applies a user's change request later.

Cost rules enforced here:
- each scene is coded once; failures and change requests are handled by edits
- free steps first: static validation, known and learned auto-fixes run before
  any render; the layout solver repairs overlaps / off-screen objects and the
  math verifier checks the equations, all without an LLM; the Fixer is only
  called when something is still wrong
- every successful repair is logged so repeated ones become free rules
- every step is checkpointed in the project folder; resumed runs skip finished work
- a ``PipelineStop`` (credits exhausted, budget reached) halts the whole run at once
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from pathlib import Path

from app import config
from app.llm.budget import Budget
from app.llm.client import LLM
from app.llm import models
from app.llm.errors import LLMConfigError, LLMRefusalError
from app.schemas.storyboard import Storyboard, scene_class_name

from . import assembler, coder, director, fixer, knowledge, layout_solver, narration, sync_metrics
from .project import Project
from .renderer import RenderResult, render_scene
from .rules import RuleStore
from .validator import validate

Log = Callable[[str], None]
DONE_STATUSES = ("passed", "passed_with_warnings")


def make_llm(project: Project, log: Log):
    budget = Budget(project.state.budget_usd, project.usage_path)
    if config.settings.demo_mode:
        from app.llm.demo import DemoLLM
        return DemoLLM(budget, log)
    stored = project.state.model
    model_id = models.resolve(stored) or models.default_model()
    option = models.BY_ID.get(model_id)
    if option is None:
        raise LLMConfigError(f"Unknown model {model_id!r}; pick one of: {', '.join(models.BY_ID)}")
    if option.provider == models.AZURE:
        from app.llm.azure import AzureLLM
        return AzureLLM(budget, log)
    if reason := models.unavailable_reason(option):
        raise LLMConfigError(f"{option.label} is not configured: {reason}.")
    # projects made with the old "claude-quality" id keep the quality profile
    return LLM(budget, log, profile="quality" if stored == "claude-quality" else None)


def _with_hints(report: str) -> str:
    hints = knowledge.hints_for(report) + knowledge.api_hints(report)
    if not hints:
        return report
    return report + "\n\nHints:\n" + "\n".join(f"- {h}" for h in hints)


def rule_store() -> RuleStore:
    return RuleStore(config.settings.rule_store_dir())


def _solve_layout(path: Path, class_name: str, r: RenderResult, render: Callable[[], RenderResult],
                  stats: dict, log: Log) -> RenderResult:
    """Repair overlaps / off-screen objects with the layout solver (free).
    Each round writes ``layout_fix`` into the file and re-renders; a round that
    does not reduce the problems is reverted and the Fixer gets them instead."""
    current = layout_solver.count_layout_violations(r.hard)
    if not current:
        return r
    stats["found"] = stats.get("found", 0) + current
    start = current
    for _ in range(2):
        result = layout_solver.solve(r.log)
        stats["runs"] = stats.get("runs", 0) + 1
        if not result.fix:
            log(f"    layout solver: {result.status}; {'; '.join(result.unfixable) or 'left to the fixer'}")
            break
        code = path.read_text()
        path.write_text(layout_solver.write_fix(code, class_name,
                                                layout_solver.compose(layout_solver.read_fix(code), result.fix)))
        r2 = render()
        after = layout_solver.count_layout_violations(r2.hard) if r2.ok else None
        if after is None or after >= current:
            path.write_text(code)
            log("    layout solver: no improvement, reverted")
            break
        log(f"    layout solver (free): {current} -> {after} layout problem(s), "
            f"moved {len(result.fix)} object(s)")
        r, current = r2, after
        if not current:
            break
    stats["fixed"] = stats.get("fixed", 0) + start - current
    return r


def _make_check(project: Project, scene_id: str, log: Log) -> Callable[[], fixer.Check]:
    path = project.scene_file(scene_id)
    class_name = scene_class_name(scene_id)
    settings = config.settings
    rules = rule_store().load() if settings.learn_rules else []
    state = project.scene(scene_id)

    def render() -> RenderResult:
        return render_scene(path, class_name, project.renders_dir / "preview" / scene_id,
                            quality="low", tts="silent", theme=project.state.theme_id,
                            symbol_colors_file=project.symbol_colors_path,
                            timeout=settings.render_timeout_s, verify_math=settings.math_verify)

    def check() -> fixer.Check:
        code = path.read_text()
        fresh = layout_solver.drop_stale_fix(code)
        if fresh != code:
            path.write_text(fresh)
            log("    layout fix was for older code; dropped (re-solved if still needed)")
        result = validate(path.read_text(), class_name, rules)
        if result.autofixes:
            path.write_text(result.code)
            state.autofixes.extend(result.autofixes)
            log(f"    auto-fixed (free): {', '.join(result.autofixes)}")
        if not result.ok:
            return fixer.Check(False, False, _with_hints(result.report()))
        r = render()
        if r.ok and settings.layout_solver:
            r = _solve_layout(path, class_name, r, render, state.layout, log)
        if r.ok:
            state.preview_video = str(r.video)
            state.math = r.math
            if r.math.get("errors") or r.math.get("warnings"):
                log(f"    math check: {r.math['errors']} error(s), {r.math['warnings']} warning(s) "
                    f"in {r.math['checked']} checked statement(s)")
        project.save()
        return fixer.Check(r.clean, r.ok, _with_hints(r.feedback()))

    return check


def _learn_from(project: Project, scene_id: str, report: str, outcome: fixer.FixOutcome, log: Log) -> None:
    if not (config.settings.learn_rules and outcome.pairs):
        return
    store = rule_store()
    before = {(r.kind, r.old, r.call) for r in store.load()}
    store.record(f"{project.id}/{scene_id}", report, outcome.pairs, outcome.clean)
    new = [r for r in store.learn(config.settings.rule_min_support) if (r["kind"], r["old"], r["call"]) not in before]
    for r in new:
        log(f"    learned a free rule from {r['support']} repairs: {r['kind']} {r['call']} {r['old']} -> {r['new'] or '(drop)'}")


def _record_outcome(project: Project, scene_id: str, outcome: fixer.FixOutcome, log: Log) -> None:
    state = project.scene(scene_id)
    state.fixer_turns += outcome.turns
    state.fixer_edits += outcome.edits
    state.last_feedback = outcome.feedback
    if outcome.clean:
        state.status = "passed"
    elif outcome.rendered:
        state.status = "passed_with_warnings"
    else:
        state.status = "failed"
    log(f"  {scene_id}: {state.status} after {outcome.turns} fixer turn(s), {outcome.edits} edit(s)")
    project.save()


def _build_scene(project: Project, llm, board: Storyboard, scene, log: Log) -> None:
    state = project.scene(scene.id)
    path = project.scene_file(scene.id)

    if not path.exists():
        log(f"  coding {scene.id}: {scene.title}")
        state.status = "coding"
        project.save()
        path.write_text(coder.write_scene(llm, board, scene))
        state.status = "coded"
        project.save()

    state.status = "rendering"
    project.save()
    check = _make_check(project, scene.id, log)
    first = check()
    if first.clean:
        state.status, state.last_feedback = "passed", first.feedback
        log(f"  {scene.id}: rendered cleanly on the first try")
        project.save()
        return

    log(f"  {scene.id}: needs fixing -> fixer (edits only)")
    state.status = "fixing"
    project.save()
    outcome = fixer.fix_scene(llm, path, scene_class_name(scene.id), check, first,
                              config.settings.fixer_max_turns, log)
    _record_outcome(project, scene.id, outcome, log)
    _learn_from(project, scene.id, first.feedback, outcome, log)


def _final_render(project: Project, scene_ids: list[str], quality: str, tts: str, log: Log) -> list[Path]:
    voice = config.settings.tts_voice if tts == "deepgram" else None
    bank = None
    if tts == "deepgram":
        # Every line of the video in one Deepgram session -> the same tone throughout.
        bank = narration.prepare([project.scene_file(s) for s in scene_ids], voice,
                                 project.root / "narration", log)
    videos = []
    for scene_id in scene_ids:
        path = project.scene_file(scene_id)
        out = project.renders_dir / "final" / scene_id
        # Reuse the last final render when neither the code nor the settings changed.
        stamp = out / "stamp.json"
        key = {"code": hashlib.sha256(path.read_bytes()).hexdigest(), "quality": quality, "tts": tts, "voice": voice,
               "narration": bank.parent.name if bank else None,
               "theme": project.state.theme_id, "align": config.settings.align,
               "colors": project.symbol_colors_path.read_text() if project.symbol_colors_path.exists() else ""}
        if stamp.exists():
            prev = json.loads(stamp.read_text())
            if prev["key"] == key and Path(prev["video"]).exists():
                videos.append(Path(prev["video"]))
                log(f"  final {scene_id}: unchanged, reused")
                continue
        kwargs = dict(quality=quality, theme=project.state.theme_id,
                      symbol_colors_file=project.symbol_colors_path,
                      timeout=config.settings.render_timeout_s * 3, verify_math=False,
                      align=config.settings.align)
        r = render_scene(path, scene_class_name(scene_id), out, tts=tts, voice=voice, narration_bank=bank, **kwargs)
        if not r.ok and tts != "silent":
            log(f"  {scene_id}: narrated render failed, retrying without narration")
            r = render_scene(path, scene_class_name(scene_id), out, tts="silent", **kwargs)
        if r.ok:
            videos.append(r.video)
            out.mkdir(parents=True, exist_ok=True)
            stamp.write_text(json.dumps({"key": key, "video": str(r.video)}))
            project.scene(scene_id).sync = sync_metrics.summarize(r.log.get("sync"))
            project.save()
            log(f"  final {scene_id}: {r.seconds}s{_sync_note(project.scene(scene_id).sync)}")
        else:
            log(f"  final {scene_id}: FAILED\n{r.error}")
    return videos


def _sync_note(s: dict) -> str:
    if not s.get("cues"):
        return ""
    return (f", {s['cues']} word cue(s) timed by {s['timing']}, {s['late']} late, "
            f"{s['dead_air_s']}s dead air")


def _assemble(project: Project, board: Storyboard, final_quality: str, log: Log) -> None:
    good = [s.id for s in board.scenes if project.scene(s.id).status in DONE_STATUSES]
    if not good:
        log("No scene rendered successfully; nothing to assemble.")
        return
    tts = config.settings.tts
    narrator = f"{tts} / {config.settings.tts_voice}" if tts == "deepgram" else tts
    log(f"Final render ({final_quality}, narration: {narrator}) of {len(good)}/{len(board.scenes)} scene(s)")
    videos = _final_render(project, good, final_quality, tts, log)
    if videos:
        assembler.concat(videos, project.final_path)
        project.state.final_video = str(project.final_path)
        project.save()
        log(f"Final video: {project.final_path}")


# ---- public steps -------------------------------------------------------------

def open_project(*, request: str | None = None, resume: Path | None = None,
                 audience: str = "curious high-school and university students",
                 budget_usd: float | None = None, theme_id: str = "3b1b",
                 max_scenes: int | None = None, model: str | None = None,
                 log: Log = print) -> Project:
    """``budget_usd`` sets the project's cap (new project) or raises/lowers it (resume)."""
    if resume:
        project = Project.load(resume)
        log(f"Resuming {project.root}")
    else:
        assert request, "request is required for a new project"
        project = Project.create(config.settings.data_dir, request, audience,
                                 max_scenes or config.settings.max_scenes, theme_id,
                                 model or models.default_model())
        log(f"Project: {project.root}")
    if budget_usd is not None or project.state.budget_usd is None:
        project.state.budget_usd = budget_usd if budget_usd is not None else config.settings.budget_usd
        project.save()
    if resume and model and model != project.state.model:
        project.state.model = model   # e.g. switch provider after one ran out of credits
        project.save()
    return project


def plan(project: Project, log: Log = print) -> Storyboard:
    board = project.load_storyboard()
    if board is not None:
        return board
    llm = make_llm(project, log)
    log("Director: planning storyboard")
    board = director.plan(llm, project.state.request, audience=project.state.audience,
                          max_scenes=project.state.max_scenes, budget_usd=project.state.budget_usd, log=log)
    project.save_storyboard(board)
    log(f"  '{board.title}': {len(board.scenes)} scene(s), {sum(len(s.beats) for s in board.scenes)} beat(s)")
    if board.scene_rationale:
        log(f"  why {len(board.scenes)} scene(s): {board.scene_rationale}")
    return board


def build(project: Project, *, final_quality: str = "high", log: Log = print) -> Project:
    board = project.load_storyboard()
    assert board is not None, "plan the storyboard first"
    llm = make_llm(project, log)
    if llm.budget.spent_usd:
        log(f"Already spent on this project: ${llm.budget.spent_usd:.3f} (budget ${llm.budget.limit_usd:.2f})")
    for scene in board.scenes:
        if project.scene(scene.id).status in DONE_STATUSES:
            continue
        try:
            _build_scene(project, llm, board, scene, log)
        except LLMRefusalError as err:
            project.scene(scene.id).status = "failed"
            project.scene(scene.id).last_feedback = str(err)
            project.save()
            log(f"  {scene.id}: skipped ({err})")
    _assemble(project, board, final_quality, log)
    return project


def run(project: Project, *, final_quality: str = "high", log: Log = print) -> Project:
    plan(project, log)
    return build(project, final_quality=final_quality, log=log)


def revise_scene(project: Project, scene_id: str, feedback: str, *, final_quality: str = "high",
                 log: Log = print) -> Project:
    """Apply a user's change request to one scene as edits (Cursor-style), then
    re-assemble. With empty feedback the scene is re-coded from its plan."""
    board = project.load_storyboard()
    scene = next(s for s in board.scenes if s.id == scene_id)
    llm = make_llm(project, log)
    path = project.scene_file(scene_id)
    state = project.scene(scene_id)

    if not feedback.strip() or not path.exists():
        log(f"  {scene_id}: re-coding from the storyboard")
        path.unlink(missing_ok=True)
        state.status = "pending"
        _build_scene(project, llm, board, scene, log)
    else:
        log(f"  {scene_id}: applying change request with edits: {feedback!r}")
        state.status = "fixing"
        project.save()
        check = _make_check(project, scene_id, log)
        request = fixer.Check(False, True,
                              f"Change requested by the user: {feedback}\n"
                              "The scene currently renders. Make this change with minimal edits "
                              "(keep everything else as is), then call render_scene.")
        outcome = fixer.fix_scene(llm, path, scene_class_name(scene_id), check, request,
                                  config.settings.fixer_max_turns, log, require_edits=True)
        if outcome.edits == 0:
            # Nothing changed; the scene is exactly as good as before.
            state.status = "passed"
            project.save()
            log(f"  {scene_id}: no edits were made")
        else:
            _record_outcome(project, scene_id, outcome, log)
    _assemble(project, board, final_quality, log)
    return project
