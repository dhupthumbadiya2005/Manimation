"""Deterministic guardrails added for the research version (no API calls):
scene-count fitting, word-level sync, layout solver, math verifier, rule learning."""

import json
import math
import sys
import wave
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.pipeline import layout_solver as L  # noqa: E402
from app.pipeline.director import scene_cap  # noqa: E402
from app.pipeline.math_verify import check_statement, check_step, split_relations, verify_log  # noqa: E402
from app.pipeline.renderer import render_scene  # noqa: E402
from app.pipeline.rules import Rule, RuleStore, apply_rules, generalize, is_safe  # noqa: E402
from app.pipeline.sync_metrics import summarize  # noqa: E402
from app.pipeline.validator import validate  # noqa: E402
from app.schemas.storyboard import Beat, ScenePlan, Storyboard  # noqa: E402
from manim_kit import align  # noqa: E402
from manim_kit.layout_log import analyze_sync  # noqa: E402


# ---- scene count ----------------------------------------------------------------------

def _board(beats_per_scene):
    scenes = [ScenePlan(id="", title=f"s{i}", goal="", techniques=[f"t{i}"],
                        beats=[Beat(narration=f"line {i}.{j}", visual="", objects=[]) for j in range(n)])
              for i, n in enumerate(beats_per_scene)]
    return Storyboard(title="x", summary="", symbol_colors=[], scenes=scenes)


def test_fit_scene_count_merges_without_losing_narration():
    board = _board([3, 1, 2, 2, 3])
    notes = board.fit_scene_count(max_scenes=3)
    assert len(board.scenes) == 3 and notes
    assert sum(len(s.beats) for s in board.scenes) == 11
    assert [b.narration for b in board.scenes[0].beats][-1] == "line 1.0"   # one-beat scene joined its neighbour


def test_scene_cap_follows_budget():
    assert scene_cap(4, None) == 4
    assert scene_cap(4, 0.75) == 4
    assert scene_cap(4, 0.10) == 1
    assert scene_cap(4, 0.01) == 1


def test_old_storyboards_without_new_fields_still_load():
    raw = {"title": "t", "summary": "s", "symbol_colors": [], "scenes": [
        {"id": "a", "title": "a", "goal": "g", "techniques": [], "beats": [{"narration": "n", "visual": "v", "objects": []}]}]}
    board = Storyboard.model_validate(raw)
    assert board.scene_rationale == "" and board.scenes[0].beats[0].cues == []


# ---- word timings -----------------------------------------------------------------------

def test_tokenize_and_find_phrase_in_order():
    words = align.tokenize("The tangent line, then the tangent line again.")
    assert [w for w, *_ in words][:3] == ["the", "tangent", "line"]
    first = align.find_phrase(words, "Tangent line")
    assert first == 1 and align.find_phrase(words, "tangent line", first + 1) == 5
    assert align.find_phrase(words, "secant") is None


def test_estimate_is_monotonic_and_inside_the_line():
    words = align.estimate("Watch the tangent line, as the point slides along the curve.", 4.0)
    starts = [w.start for w in words]
    assert starts == sorted(starts) and words[0].start >= 0 and words[-1].end <= 4.0
    # the comma adds a pause after "line"
    i = [w.word for w in words].index("line")
    assert words[i + 1].start - words[i].end > 0.05


def test_match_words_interpolates_misheard_words():
    script = ["the", "slope", "is", "two", "x"]
    heard = [("the", 0.1, 0.2), ("slow", 0.2, 0.5), ("is", 0.5, 0.6), ("two", 0.6, 0.8), ("x", 0.8, 1.0)]
    out = align.match_words(script, heard, 1.0)
    assert [w.word for w in out] == script and out[1].start == pytest.approx(0.2)


def _tone_wav(path, segments, rate=16000):
    """Synthetic 'speech': bursts of tone at the given (start, end) seconds."""
    total = int(rate * (segments[-1][1] + 0.3))
    samples = [0] * total
    for a, b in segments:
        for i in range(int(a * rate), int(b * rate)):
            samples[i] = int(12000 * math.sin(2 * math.pi * 220 * i / rate))
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1), w.setsampwidth(2), w.setframerate(rate)
        w.writeframes(b"".join(int(s).to_bytes(2, "little", signed=True) for s in samples))


def test_energy_alignment_maps_phrases_to_pauses(tmp_path):
    wav = tmp_path / "line.wav"
    _tone_wav(wav, [(0.3, 1.0), (1.4, 2.4)])
    words = align.energy(wav, "One two three, four five six.")
    assert words[0].start == pytest.approx(0.3, abs=0.03)
    assert words[3].start == pytest.approx(1.4, abs=0.03)      # first word after the comma starts the 2nd burst


# ---- sync analysis ------------------------------------------------------------------------

def test_sync_violations():
    sync = {"sync_on": True, "lines": [{"index": 0, "start_t": 0, "speech_s": 3, "end_t": 7}],
            "cues": [{"line": 0, "phrase": "slope", "natural_t": 2.5, "target_t": 1.0, "actual_t": 2.5},
                     {"line": 0, "phrase": "nope", "natural_t": 1.0, "error": "'nope' is not in the narration"}]}
    kinds = {v["type"]: v["severity"] for v in analyze_sync(sync)}
    assert kinds == {"cue_late": "hard", "cue_missing": "hard", "dead_air": "soft"}
    assert summarize(sync)["late"] == 1


SYNC_SCENE = '''from manim import *
from manim_kit import *


class Scene01(ThemedVoiceoverScene):
    def construct(self):
        with self.voiceover(text="First the circle, and then the square appears.") as tracker:
            self.play(Create(Circle(color=T.primary).shift(LEFT * 2)), run_time=0.5)
            self.wait_until_word("square")
            self.play(Create(Square(color=T.secondary).shift(RIGHT * 2)), run_time=0.5)
'''


@pytest.mark.render
def test_wait_until_word_starts_animation_on_the_word(tmp_path):
    f = tmp_path / "scene_01.py"
    f.write_text(SYNC_SCENE)
    r = render_scene(f, "Scene01", tmp_path / "out")
    assert r.ok, r.error
    cue = r.log["sync"]["cues"][0]
    assert cue["target_t"] > cue["natural_t"] + 0.5          # it had to wait for the word
    assert abs(cue["actual_t"] - cue["target_t"]) < 0.1      # and started on it
    assert r.clean


# ---- layout solver -----------------------------------------------------------------------

OVERLAP_SCENE = '''from manim import *
from manim_kit import *


class Scene01(ThemedVoiceoverScene):
    def construct(self):
        with self.voiceover(text="Two labels collide and an equation runs off screen.") as tracker:
            a = Text("first label", font_size=36).move_to(UP * 0.5)
            b = Text("second label", font_size=36).move_to(UP * 0.3 + RIGHT * 0.4)
            eq = tex("a^2 + b^2 = c^2").move_to(RIGHT * 6.6 + DOWN * 2)
            self.play(FadeIn(a), FadeIn(b), Write(eq))
'''


def _snap(objects):
    return {"snapshots": [{"index": 0, "t": 1.0, "objects": objects}]}


def _obj(oid, box, text=True, group=None, dynamic=False):
    top = {"group": group if group is not None else oid, "id": oid, "kind": "Text", "label": f"o{oid}",
           "box": box, "is_text": False, "is_background": False, "dynamic": dynamic}
    return [top, {**top, "is_text": True}] if text else [top]


def test_solver_separates_overlapping_texts_minimally():
    log = _snap(_obj(1, [-1, 1, 0, 0.4]) + _obj(2, [-0.8, 1.2, 0.2, 0.6]))
    res = L.solve(log)
    assert res.status == "ok" and set(res.fix) == {1, 2}
    dy1, dy2 = res.fix[1][1], res.fix[2][1]
    # vertical overlap 0.2 + gap 0.15 = 0.35, split evenly (least total movement); no horizontal move
    assert dy2 - dy1 == pytest.approx(0.2 + L.GAP, abs=1e-3) and dy1 + dy2 == pytest.approx(0, abs=1e-3)
    assert res.fix[1][0] == 0 and res.fix[2][0] == 0


def test_solver_brings_objects_back_into_frame_and_scales_oversized():
    log = _snap(_obj(1, [6.0, 8.0, 0, 0.5]) + _obj(2, [-9, 9, -1, 1]))
    res = L.solve(log)
    assert res.fix[1][0] == pytest.approx(-(8.0 - (L.FRAME_WIDTH / 2 - L.MARGIN)), abs=1e-3)
    assert res.fix[2][2] < 1.0


def test_solver_leaves_dynamic_objects_to_the_fixer():
    log = _snap(_obj(1, [6.0, 8.0, 0, 0.5], dynamic=True))
    res = L.solve(log)
    assert not res.fix and res.unfixable


def test_fix_line_roundtrip_and_staleness():
    code = OVERLAP_SCENE
    fixed = L.write_fix(code, "Scene01", {3: (0.1, -0.2, 1.0)})
    assert L.read_fix(fixed) == {3: (0.1, -0.2, 1.0)} and L.drop_stale_fix(fixed) == fixed
    assert validate(fixed, "Scene01").ok
    edited = fixed.replace("first label", "first")
    assert L.drop_stale_fix(edited) == L.strip_fix(edited)
    assert L.compose({3: (0.1, 0, 1)}, {3: (-0.1, 0.2, 0.5)}) == {3: (0.0, 0.2, 0.5)}


@pytest.mark.render
def test_solver_repairs_a_rendered_scene_without_an_llm(tmp_path):
    f = tmp_path / "scene_01.py"
    f.write_text(OVERLAP_SCENE)
    r = render_scene(f, "Scene01", tmp_path / "out")
    assert {v["type"] for v in r.violations} >= {"text_overlap", "out_of_frame"}
    res = L.solve(r.log)
    f.write_text(L.write_fix(f.read_text(), "Scene01", res.fix))
    r2 = render_scene(f, "Scene01", tmp_path / "out")
    assert r2.ok and L.count_layout_violations(r2.violations) == 0
    assert set(r2.log["fixes_applied"]) == set(res.fix)


# ---- math verifier --------------------------------------------------------------------------

@pytest.mark.parametrize("tex,verdict", [
    (r"2^{10} = 1024", "ok"), (r"2^{10} = 1042", "error"),
    (r"1000(1.1)^{10} \approx 2593.74", "ok"), (r"\pi \approx 3.1427", "error"),
    (r"\frac{d}{dx} x^2 = 2x", "identity"), (r"\frac{d}{dx} x^2 = x", "error"),
    (r"\int_0^{\pi} \sin x \, dx = 2", "ok"), (r"e^{i\pi} + 1 = 0", "ok"),
    (r"(a+b)^2 = a^2 + 2ab + b^2", "identity"), (r"(a+b)^2 = a^2 + b^2", "warning"),
    (r"x^2 + 6x - 7 = 0", "condition"), (r"\text{speed} = 20", "unverified"),
])
def test_statements(tex, verdict):
    lhs, op, rhs = split_relations(tex)[0]
    assert check_statement(lhs, op, rhs, tex)[0] == verdict


@pytest.mark.parametrize("a,b,verdict", [
    ("x^2 + 6x - 7 = 0", "x^2 + 6x = 7", "ok"),
    ("x^2 + 6x + 9 = 16", "(x + 3)^2 = 16", "ok"),
    ("x^2 + 6x = 7", "x^2 + 6x + 9 = 15", "error"),
    ("x^2 = 16", "x = 4", "warning"),
    ("F = ma", r"a = \frac{F}{m}", "ok"),
    ("F = ma", "a = F m", "error"),
    ("v^2 = u^2 + 2as", r"v = \sqrt{u^2 + 2as}", "ok"),
])
def test_derivation_steps(a, b, verdict):
    assert check_step(a, b)[0] == verdict


def test_verify_log_reports_hard_errors_with_time():
    log = {"snapshots": [{"t": 2.0, "objects": [{"tex": "2 + 2 = 5"}]}],
           "derivations": [{"t": 3.0, "from": "2x = 6", "to": "x = 4"}]}
    report = verify_log(log)
    assert [e["type"] for e in report.errors] == ["math_error", "derivation_error"]
    assert report.errors[0]["first_t"] == 2.0 and report.summary()["errors"] == 2


# ---- rule learning ----------------------------------------------------------------------------

def test_generalize_supported_edit_shapes():
    assert generalize("self.play(ShowCreation(c))", "self.play(Create(c))") == [Rule("rename_name", "ShowCreation", "Create")]
    assert generalize("Axes(x_range=[0, 5], x_min=0)", "Axes(x_range=[0, 5])") == [Rule("drop_kwarg", "x_min", "", "Axes")]
    assert generalize("Text('a', size=30)", "Text('a', font_size=30)") == [Rule("rename_kwarg", "size", "font_size", "Text")]
    assert generalize("dot.move_to(LEFT * 2)", "dot.move_to(LEFT * 3)") == []


def test_rules_need_support_and_safety(tmp_path):
    store = RuleStore(tmp_path)
    edit = ("Text('a', size=30)", "Text('a', font_size=30)")
    store.record("p1/scene_01", "err", [edit], clean=True)
    assert store.learn(min_support=2) == []
    store.record("p1/scene_01", "err", [edit], clean=True)        # same scene again: no new support
    assert store.learn(min_support=2) == []
    store.record("p2/scene_01", "err", [edit], clean=True)
    assert [r["kind"] for r in store.learn(min_support=2)] == ["rename_kwarg"]
    # renaming a real Manim name / dropping an accepted keyword is never learned
    assert not is_safe(Rule("rename_name", "Circle", "Square"))
    assert not is_safe(Rule("drop_kwarg", "radius", "", "Circle"))


def test_learned_rules_apply_in_the_validator():
    code = '''from manim import *
from manim_kit import *

class Scene01(ThemedVoiceoverScene):
    def construct(self):
        with self.voiceover(text="Hi") as tracker:
            ax = Axes(x_range=[0, 5],
                      x_min=0, y_range=[0, 3])
            self.play(Create(ax), Write(Text("hi", size=30)))
'''
    rules = [Rule("drop_kwarg", "x_min", "", "Axes"), Rule("rename_kwarg", "size", "font_size", "Text")]
    new, fixes = apply_rules(code, rules)
    assert "x_min" not in new and "font_size=30" in new and len(fixes) == 2
    r = validate(code, "Scene01", rules)
    assert r.ok and r.code == new and any("learned rule" in a for a in r.autofixes)
    json.dumps(fixes)


@pytest.mark.render
def test_pipeline_check_repairs_layout_for_free(tmp_path, monkeypatch):
    """The orchestrator's check (validate -> render -> solver) returns a clean
    scene without any Fixer call when the solver can repair the layout."""
    from app.pipeline import orchestrator
    from app.pipeline.project import Project

    project = Project.create(tmp_path, "overlap test", "students", 1)
    project.scene_file("scene_01").write_text(OVERLAP_SCENE)
    project.symbol_colors_path.write_text("{}")     # written with the storyboard in a real run
    logs = []
    check = orchestrator._make_check(project, "scene_01", logs.append)
    result = check()
    assert result.clean, result.feedback
    state = project.scene("scene_01")
    assert state.layout["found"] >= 2 and state.layout["fixed"] == state.layout["found"]
    assert "layout_fix = {" in project.scene_file("scene_01").read_text()
    assert any("layout solver (free)" in line for line in logs)


ERROR_SCENE = '''from manim import *
from manim_kit import *


class Scene01(ThemedVoiceoverScene):
    def construct(self):
        with self.voiceover(text="One, two, three.") as tracker:
            for i in range(6):
                self.play(FadeIn(Dot(RIGHT * i)), run_time=0.2)
            x = [1, 2] + np.array([1, 2, 3])
'''


@pytest.mark.render
def test_render_error_keeps_the_exception_not_the_progress_log(tmp_path):
    """Manim's INFO log used to push the traceback out of the Fixer's report."""
    f = tmp_path / "scene_01.py"
    f.write_text(ERROR_SCENE)
    r = render_scene(f, "Scene01", tmp_path / "out")
    assert not r.ok and "ValueError: operands could not be broadcast" in r.error
    assert "partial_movie_files" not in r.error


def test_zone_center_is_a_3d_point():
    from manim_kit.zones import ZONES
    assert len(ZONES["CENTER"].center) == 3


def test_project_paths_are_absolute(tmp_path, monkeypatch):
    from app.pipeline.project import Project
    monkeypatch.chdir(tmp_path)
    assert Project(Path("data/projects/x")).scene_file("scene_01").is_absolute()


# Real false alarms seen in generated videos (2026-10-13); each cost extra Fixer turns.

def test_plugging_numbers_into_a_formula_is_not_a_wrong_step():
    verdict, _ = check_step(r"R  = \frac{  v ^2 \sin(2  \theta )}{  g  }", r"R = \frac{20^2 \sin(90^\circ)}{9.8}")
    assert verdict != "error"


def test_degrees_are_understood():
    tex = r"R = \frac{20^2 \sin(90^\circ)}{9.8} \approx 40.8"
    lhs, op, rhs = split_relations(tex)[1]
    assert check_statement(lhs, op, rhs, tex)[0] == "ok"


def test_a_list_of_answers_is_not_a_chain():
    assert split_relations(r"x = 2, \; x = 3") == [("x", "=", "2"), ("x", "=", "3")]
    assert check_step(r"x = 3 \quad \text{or} \quad x = 2", r"x = 2, \; x = 3")[0] == "ok"
    report = verify_log({"snapshots": [{"t": 1.0, "objects": [{"tex": r"x = 2, \; x = 3"}]}], "derivations": []})
    assert report.errors == []


def test_value_trackers_are_not_on_screen_objects():
    from manim import ValueTracker
    from manim_kit.layout_log import _is_visible
    assert not _is_visible(ValueTracker(10))
