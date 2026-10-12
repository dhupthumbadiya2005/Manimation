"""Fault-injection benchmark for the math verifier (free: no LLM, no render).

Takes correct on-screen statements and derivation chains (a curated STEM set
plus every equation chain in the cookbook), injects one realistic mistake at a
time (wrong number, flipped sign, wrong exponent, dropped term, swapped
operator) and reports:

- false-positive rate: correct items flagged as wrong (want ~0)
- detection rate (recall): injected mistakes that are caught
- coverage: share of items the verifier could check at all

    uv run python scripts/math_eval.py               # summary
    uv run python scripts/math_eval.py --show-missed # list undetected mutations
"""

from __future__ import annotations

import argparse
import ast
import json
import random
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.config import KNOWLEDGE_DIR  # noqa: E402
from app.pipeline.math_verify import check_statement, check_step, split_relations  # noqa: E402

# Correct statements a STEM explainer video would show (numeric facts and identities).
STATEMENTS = [
    r"2^{10} = 1024", r"\sqrt{3^2 + 4^2} = 5", r"1000(1.1)^{10} \approx 2593.74", r"\pi \approx 3.1416",
    r"e \approx 2.718", r"\frac{1}{2} + \frac{1}{3} = \frac{5}{6}", r"6! = 720", r"\binom{5}{2} = 10",
    r"(a+b)^2 = a^2 + 2ab + b^2", r"(a-b)(a+b) = a^2 - b^2", r"\sin^2\theta + \cos^2\theta = 1",
    r"\frac{d}{dx} x^2 = 2x", r"\frac{d}{dx} \sin x = \cos x", r"\frac{d}{dx} e^x = e^x",
    r"\int_0^1 x^2 \, dx = \frac{1}{3}", r"\int_0^{\pi} \sin x \, dx = 2", r"\sum_{k=1}^{10} k = 55",
    r"\lim_{h \to 0} \frac{(x+h)^2 - x^2}{h} = 2x", r"e^{i\pi} + 1 = 0", r"\log_2 8 = 3",
    r"\frac{1}{2} \cdot 9.8 \cdot 2^2 = 19.6", r"20 - \frac{1}{2} \cdot 9.8 \cdot 1^2 = 15.1",
    r"\cos 60^{\circ} = \frac{1}{2}", r"\tan\theta = \frac{\sin\theta}{\cos\theta}",
    r"x^3 \cdot x^2 = x^5", r"\frac{x^6}{x^2} = x^4", r"(2x)^3 = 8x^3", r"\sqrt{2} \approx 1.414",
    r"3 \times 4 + 5 = 17", r"\frac{3}{4} = 0.75", r"0.1 + 0.2 = 0.3", r"100 \cdot 1.05^2 = 110.25",
    r"\frac{2\pi}{4} = \frac{\pi}{2}", r"\sin\frac{\pi}{6} = \frac{1}{2}", r"\frac{d}{dx} (3x^2 + 2x) = 6x + 2",
]

# Correct derivations: each consecutive pair is one step shown as an equation morph.
CHAINS = [
    ["x^2 + 6x - 7 = 0", "x^2 + 6x = 7", "x^2 + 6x + 9 = 16", "(x + 3)^2 = 16"],
    ["2x + 4 = 10", "2x = 6", "x = 3"],
    ["F = ma", r"a = \frac{F}{m}"],
    ["v^2 = u^2 + 2as", r"v = \sqrt{u^2 + 2as}"],
    ["a^2 + b^2 = c^2", r"c = \sqrt{a^2 + b^2}"],
    ["y = mx + c", r"m = \frac{y - c}{x}"],
    [r"A = \pi r \cdot r", r"A = \pi r^2"],
    ["3x - 5 = 2x + 1", "3x - 2x = 1 + 5", "x = 6"],
    [r"\frac{x}{4} + 1 = 3", r"\frac{x}{4} = 2", "x = 8"],
    ["E = mc^2", r"m = \frac{E}{c^2}"],
    [r"h = \frac{1}{2} g t^2", r"t^2 = \frac{2h}{g}", r"t = \sqrt{\frac{2h}{g}}"],
    ["(x - 2)(x + 5) = 0", "x^2 + 3x - 10 = 0"],
    ["5x + 3 = 18", "5x = 15", "x = 3"],
    [r"PV = nRT", r"P = \frac{nRT}{V}"],
    ["x^2 - 9 = 0", "x^2 = 9"],
]


def cookbook_chains() -> list[list[str]]:
    """equation_chain(self, [...]) step lists from the tested cookbook scenes."""
    chains = []
    for path in sorted((KNOWLEDGE_DIR / "cookbook").glob("*.py")):
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "equation_chain"
                    and len(node.args) >= 2 and isinstance(node.args[1], ast.List)):
                steps = [e.value.replace("{{", "").replace("}}", "") for e in node.args[1].elts
                         if isinstance(e, ast.Constant) and isinstance(e.value, str)]
                if len(steps) >= 2:
                    chains.append(steps)
    return chains


# ---- mutations ----------------------------------------------------------------------------

def _numbers(tex: str) -> list[re.Match]:
    return [m for m in re.finditer(r"(?<![\w\\^_.{])\d+(?:\.\d+)?", tex)]


def mutations(tex: str, rng: random.Random) -> list[tuple[str, str]]:
    """(kind, mutated tex) variants that change the mathematics."""
    out = []
    nums = _numbers(tex)
    if nums:
        m = rng.choice(nums)
        val = m.group()
        if "." in val:
            new = f"{float(val) + 10 ** -len(val.split('.')[1]) * rng.choice([3, 7, 11]):.{len(val.split('.')[1])}f}"
        else:
            new = str(int(val) + rng.choice([1, 2, 3])) if int(val) < 10 else str(int(val) + rng.choice([1, 10, 9]))
        out.append(("wrong_number", tex[:m.start()] + new + tex[m.end():]))
    signs = [m.start() for m in re.finditer(r"(?<=\s)[+-](?=\s)", tex)]
    if signs:
        i = rng.choice(signs)
        out.append(("flipped_sign", tex[:i] + ("-" if tex[i] == "+" else "+") + tex[i + 1:]))
    exps = list(re.finditer(r"\^(\d)", tex))
    if exps:
        m = rng.choice(exps)
        out.append(("wrong_exponent", tex[:m.start(1)] + str(int(m.group(1)) % 4 + 2) + tex[m.end(1):]))
    if r"\cdot" in tex:
        out.append(("swapped_operator", tex.replace(r"\cdot", "+", 1)))
    return [(k, t) for k, t in out if t != tex]


# ---- evaluation ----------------------------------------------------------------------------

def statement_verdict(tex: str) -> str:
    verdicts = [check_statement(lhs, op, rhs, tex)[0] for lhs, op, rhs in split_relations(tex) if op in ("=", r"\approx")]
    if any(v in ("error", "warning") for v in verdicts):
        return "flagged"
    if any(v in ("ok", "identity") for v in verdicts):
        return "passed"
    return "unverified"


def step_verdict(a: str, b: str) -> str:
    v = check_step(a, b)[0]
    return {"error": "flagged", "warning": "flagged", "ok": "passed"}.get(v, "unverified")


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--seed", type=int, default=0)
    p.add_argument("--show-missed", action="store_true")
    p.add_argument("--out", type=Path)
    args = p.parse_args()
    rng = random.Random(args.seed)
    chains = CHAINS + cookbook_chains()

    rows = []
    for tex in STATEMENTS:
        rows.append({"item": "statement", "kind": "original", "tex": tex, "verdict": statement_verdict(tex)})
        for kind, mutated in mutations(tex, rng):
            rows.append({"item": "statement", "kind": kind, "tex": mutated, "verdict": statement_verdict(mutated)})
    for chain in chains:
        for i in range(1, len(chain)):
            rows.append({"item": "step", "kind": "original", "tex": f"{chain[i - 1]}  =>  {chain[i]}",
                         "verdict": step_verdict(chain[i - 1], chain[i])})
            for kind, mutated in mutations(chain[i], rng):
                rows.append({"item": "step", "kind": kind, "tex": f"{chain[i - 1]}  =>  {mutated}",
                             "verdict": step_verdict(chain[i - 1], mutated)})

    def rate(sel, verdict):
        checked = [r for r in sel if r["verdict"] != "unverified"]
        return (sum(r["verdict"] == verdict for r in checked), len(checked), len(sel))

    report = {}
    for item in ("statement", "step", "all"):
        sel = [r for r in rows if item == "all" or r["item"] == item]
        orig = [r for r in sel if r["kind"] == "original"]
        mut = [r for r in sel if r["kind"] != "original"]
        fp, orig_checked, orig_n = rate(orig, "flagged")
        tp, mut_checked, mut_n = rate(mut, "flagged")
        report[item] = {
            "correct_items": orig_n, "coverage_correct": round(orig_checked / max(orig_n, 1), 3),
            "false_positive_rate": round(fp / max(orig_checked, 1), 3),
            "mutations": mut_n, "coverage_mutated": round(mut_checked / max(mut_n, 1), 3),
            "detection_rate_checked": round(tp / max(mut_checked, 1), 3),
            "detection_rate_all": round(tp / max(mut_n, 1), 3),
        }
    by_kind = {}
    for kind in sorted({r["kind"] for r in rows} - {"original"}):
        sel = [r for r in rows if r["kind"] == kind]
        tp, checked, n = rate(sel, "flagged")
        by_kind[kind] = {"n": n, "detected": tp, "unverified": n - checked}
    report["by_mutation"] = by_kind

    print(json.dumps(report, indent=1))
    false_pos = [r for r in rows if r["kind"] == "original" and r["verdict"] == "flagged"]
    if false_pos:
        print("\nFalse positives:")
        for r in false_pos:
            print("  ", r["tex"])
    if args.show_missed:
        print("\nMissed mutations:")
        for r in rows:
            if r["kind"] != "original" and r["verdict"] != "flagged":
                print(f"   [{r['verdict']}] {r['kind']}: {r['tex']}")
    if args.out:
        args.out.write_text(json.dumps({"report": report, "rows": rows}, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
