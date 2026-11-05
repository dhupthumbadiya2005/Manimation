"""Math verifier: is the mathematics shown on screen actually correct?

Renders only prove that code runs and looks tidy. This checks what the video
*claims*, using the TeX the scene really displayed (from the layout log), with
SymPy and numeric sampling. No LLM, no cost, runs in milliseconds.

Checks
- **numeric statements** (no free symbols): ``2^{10} = 1024``, ``1000(1.1)^{10}
  \\approx 2593.74``. Both sides are evaluated; the tolerance follows the
  precision written on screen. A false one is a hard error.
- **identities** with symbols are recorded as verified when they hold at random
  points; equations that are conditions (``x^2 + 6x - 7 = 0``) are not judged
  on their own.
- **derivation steps**: when one equation morphs into the next
  (``TransformMatchingTex`` / ``equation_chain``), the new step must follow
  from the previous one. Equivalent (same solutions / proportional / one side
  substituted) passes; a step that neither implies nor is implied by the
  previous one is a hard error; a one-directional step (e.g. a root lost when
  taking a square root) is a soft warning.

Anything that cannot be parsed (words in ``\\text{}``, units, set notation)
is counted as *unverified*, never as an error, so the false-positive rate stays
low; ``coverage`` in the report says how much was actually checked.
"""

from __future__ import annotations

import math
import random
import re
from dataclasses import dataclass, field
from typing import Any

RELATIONS = [r"\approx", r"\neq", r"\leq", r"\geq", r"\le", r"\ge", "=", "<", ">"]
CHECKED_RELATIONS = {"=", r"\approx"}
STRIP = [r"\left", r"\right", r"\displaystyle", r"\,", r"\;", r"\!", r"\limits"]
# Words / spacing that separate items of a list ("x = 3 \quad\text{or}\quad x = 2").
LIST_SEPARATORS = re.compile(r"\\text\{\s*(or|and)\s*\}|\\qquad|\\quad")
DEGREES = re.compile(r"(\d+(?:\.\d+)?)\s*\^\s*\{?\s*\\circ\s*\}?")
UNPARSEABLE = re.compile(r"\\(text|mathrm|operatorname|mbox|textbf|underbrace|overbrace|cases|begin|end|"
                         r"ldots|cdots|dots|in|forall|exists|rightarrow|Rightarrow|implies|iff|mid)(?![a-zA-Z])"
                         r"|%|\\{|\\}|\[|\]|\\\\|&")
CALCULUS = re.compile(r"\\frac\{d\w*\}\{d|\\int|\\lim|\\sum|\\prod|\\partial")
DECIMAL = re.compile(r"(?<![\w.])(\d+)\.(\d+)(?![\w.])")
SAMPLES = 6
EPS = 1e-7


@dataclass
class MathReport:
    statements: int = 0        # distinct relations seen on screen
    checked: int = 0           # relations / steps actually verified (pass or fail)
    unverified: int = 0
    steps: int = 0             # derivation steps seen
    errors: list[dict[str, Any]] = field(default_factory=list)
    verified: list[str] = field(default_factory=list)

    @property
    def coverage(self) -> float:
        total = self.checked + self.unverified
        return round(self.checked / total, 3) if total else 0.0

    def summary(self) -> dict[str, Any]:
        return {"statements": self.statements, "steps": self.steps, "checked": self.checked,
                "unverified": self.unverified, "coverage": self.coverage,
                "errors": len([e for e in self.errors if e["severity"] == "hard"]),
                "warnings": len([e for e in self.errors if e["severity"] == "soft"])}


# ---- TeX -> SymPy ------------------------------------------------------------------

def _clean(tex: str) -> str:
    t = tex.replace("{{", "{").replace("}}", "}")
    t = DEGREES.sub(r"(\1 \\cdot \\frac{\\pi}{180})", t)        # 90^\circ -> 90*pi/180
    t = LIST_SEPARATORS.sub(",", t)
    for s in STRIP:
        t = t.replace(s, " ")
    t = re.sub(r"\\(dfrac|tfrac)", r"\\frac", t)
    t = re.sub(r"\\boxed\{(.*)\}", r"\1", t)
    t = re.sub(r"\\color\{[^}]*\}", "", t)
    t = re.sub(r"\\(big|Big|bigg|Bigg)[lr]?", "", t)
    return t.strip().rstrip(".,;").strip()


def split_items(tex: str) -> list[str]:
    """A list of results such as ``x = 3, \\; x = 2`` or ``x = 3 \\quad\\text{or}\\quad x = 2``
    is several statements, not one chain: split at top-level commas / semicolons."""
    t = _clean(tex)
    items, depth, last = [], 0, 0
    for i, c in enumerate(t):
        if c in "{([":
            depth += 1
        elif c in "})]":
            depth -= 1
        elif depth == 0 and c in ",;":
            items.append(t[last:i])
            last = i + 1
    items.append(t[last:])
    return [x.strip() for x in items if x.strip()]


def split_relations(tex: str) -> list[tuple[str, str, str]]:
    """``a = b \\approx c`` -> [(a, '=', b), (b, '\\approx', c)], split only at
    bracket depth 0, separately for each item of a list."""
    items = split_items(tex)
    if len(items) > 1:
        return [rel for item in items for rel in split_relations(item)]
    t = items[0] if items else ""
    parts, ops, depth, i, last = [], [], 0, 0, 0
    while i < len(t):
        c = t[i]
        if c in "{([":
            depth += 1
        elif c in "})]":
            depth -= 1
        elif depth == 0:
            for rel in RELATIONS:
                if t.startswith(rel, i) and not (rel.startswith("\\") and t[i + len(rel):i + len(rel) + 1].isalpha()):
                    parts.append(t[last:i])
                    ops.append(rel)
                    i += len(rel)
                    last = i
                    break
            else:
                i += 1
                continue
            continue
        i += 1
    parts.append(t[last:])
    return [(parts[k].strip(), ops[k], parts[k + 1].strip()) for k in range(len(ops))]


def _decimals(side: str) -> int | None:
    found = [len(m.group(2)) for m in DECIMAL.finditer(side)]
    return max(found) if found else None


def parse(side: str, context: str = ""):
    """SymPy expression for one side, or None if it cannot be checked."""
    if not side or UNPARSEABLE.search(side) or r"\pm" in side or r"\mp" in side:
        return None
    if re.search(r"\\to(?![a-zA-Z])", side) and r"\lim" not in side:
        return None
    try:
        from sympy import E, I, pi
        from sympy.parsing.latex import parse_latex
        expr = parse_latex(side)
    except Exception:
        return None
    if getattr(expr, "is_Relational", False) or not hasattr(expr, "free_symbols"):
        return None
    subs = {}
    names = {s.name: s for s in expr.free_symbols}
    if "pi" in names:   # \pi inside sub/superscripts comes back as a plain symbol
        subs[names["pi"]] = pi
    if "e" in names and (re.search(r"(?<![a-zA-Z\\])e\s*\^", context) or side.strip() == "e"):
        subs[names["e"]] = E
    if "i" in names and re.search(r"e\s*\^\s*\{[^}]*\bi|\bi\s*\\sin", context):
        subs[names["i"]] = I
    if subs:
        expr = expr.subs(subs)
    try:
        expr = expr.doit()
    except Exception:
        return None
    return expr


# ---- numeric helpers ------------------------------------------------------------------

def _num(expr, point: dict | None = None) -> complex | None:
    try:
        v = complex(expr.evalf(subs=point or {}, n=30))
    except Exception:
        return None
    if math.isnan(v.real) or math.isinf(v.real) or math.isnan(v.imag) or math.isinf(v.imag):
        return None
    return v


def _points(symbols, n: int = SAMPLES, seed: int = 7) -> list[dict]:
    rng = random.Random(seed)
    return [{s: rng.uniform(0.6, 2.4) for s in symbols} for _ in range(n)]


def _vanishes(expr, symbols) -> bool | None:
    """True if ``expr`` is 0 at every sample point, False if not, None if undecidable."""
    vals = [_num(expr, p) for p in _points(symbols)]
    vals = [v for v in vals if v is not None]
    if len(vals) < 3:
        return None
    scale = max(1.0, *(abs(v) for v in vals))
    return all(abs(v) < EPS * scale for v in vals)


def _single_symbol(expr):
    from sympy import Symbol
    return expr if isinstance(expr, Symbol) else None


# ---- checks ---------------------------------------------------------------------------

def check_statement(lhs_tex: str, op: str, rhs_tex: str, context: str) -> tuple[str, str]:
    """('ok'|'error'|'warning'|'identity'|'condition'|'unverified', detail)."""
    lhs, rhs = parse(lhs_tex, context), parse(rhs_tex, context)
    if lhs is None or rhs is None:
        return "unverified", ""
    symbols = lhs.free_symbols | rhs.free_symbols
    if not symbols:
        a, b = _num(lhs), _num(rhs)
        if a is None or b is None:
            return "unverified", ""
        digits = _decimals(rhs_tex) if _decimals(rhs_tex) is not None else _decimals(lhs_tex)
        tol = 0.5 * 10 ** -digits * 1.001 if digits is not None else 1e-9 * max(1.0, abs(b))
        if op == r"\approx":
            # rounded to what is written: one unit in the last digit shown
            # (2593.74 -> 0.01, 2600 -> 100, 3 -> 1)
            tol = max(tol, _unit(rhs_tex if _numeric_literal(rhs_tex) else lhs_tex) * 1.001)
        if abs(a - b) <= tol + 1e-12:
            return "ok", ""
        return "error", f"left side = {_fmt(a)}, right side = {_fmt(b)}"
    held = _vanishes(lhs - rhs, symbols)
    if held is None:
        return "unverified", ""
    if held:
        return "identity", ""
    # A derivative / integral / limit / sum evaluated on one side states an
    # identity, not an equation to solve: it must hold everywhere.
    if CALCULUS.search(lhs_tex + " " + rhs_tex):
        return "error", "the two sides are not equal (checked at random points)"
    # Several symbols, the same ones on both sides, e.g. (a+b)^2 = a^2 + b^2:
    # almost always meant as an identity. Not certain, so only a warning.
    if len(symbols) >= 2 and lhs.free_symbols == rhs.free_symbols and not _single_symbol(lhs) \
            and not _single_symbol(rhs):
        return "warning", f"does not hold for all values of {', '.join(sorted(map(str, symbols)))}"
    return "condition", ""


def _numeric_literal(tex: str) -> bool:
    return bool(re.fullmatch(r"\s*-?\d+(\.\d+)?\s*", tex))


def _unit(tex: str) -> float:
    m = re.fullmatch(r"\s*-?(\d+)(?:\.(\d+))?\s*", tex)
    if not m:
        return 0.0
    if m.group(2):
        return 10.0 ** -len(m.group(2))
    trailing = len(m.group(1)) - len(m.group(1).rstrip("0"))
    return 10.0 ** min(trailing, len(m.group(1)) - 1)


def _fmt(v: complex) -> str:
    if abs(v.imag) < 1e-12:
        r = v.real
        return f"{r:.6g}"
    return f"{v:.4g}"


def _equation(tex: str, context: str):
    """(lhs, rhs) of the first '=' relation, parsed; else None."""
    rels = [r for r in split_relations(tex) if r[1] == "="]
    if not rels:
        return None
    lhs = parse(rels[0][0], context)
    rhs = parse(rels[-1][2], context)
    if lhs is None or rhs is None:
        return None
    return lhs, rhs


def _roots(diff, sym) -> set | None:
    from sympy import Poly, PolynomialError
    try:
        poly = Poly(diff, sym)
    except (PolynomialError, Exception):
        return None
    if poly.degree() < 1 or poly.degree() > 8 or poly.free_symbols - {sym}:
        return None
    try:
        return {complex(round(complex(r).real, 6), round(complex(r).imag, 6)) for r in poly.nroots(n=15)}
    except Exception:
        return None


def _implies(a, b, symbols) -> bool | None:
    """Does equation a (lhs, rhs) imply equation b? Decided by substituting a
    side that is a single symbol (``v = ...`` style), else None."""
    for lhs, rhs in ((a[0], a[1]), (a[1], a[0])):
        s = _single_symbol(lhs)
        if s is not None and s not in rhs.free_symbols:
            diff_b = (b[0] - b[1]).subs(s, rhs)
            return _vanishes(diff_b, symbols - {s} or symbols)
    return None


def check_step(prev_tex: str, next_tex: str) -> tuple[str, str]:
    """('ok'|'error'|'warning'|'unverified', detail) for one derivation step."""
    ctx = prev_tex + " " + next_tex
    if len(split_items(prev_tex)) > 1 or len(split_items(next_tex)) > 1:
        # Lists of results (x = 3 or x = 2): same set in any order passes; each
        # item is checked as a statement on its own.
        same = sorted(split_items(prev_tex)) == sorted(split_items(next_tex))
        return ("ok", "") if same else ("unverified", "")
    a, b = _equation(prev_tex, ctx), _equation(next_tex, ctx)
    if a is None or b is None:
        # Expression -> expression (no '='): must be the same value.
        ea, eb = parse(_clean(prev_tex), ctx), parse(_clean(next_tex), ctx)
        if ea is None or eb is None or "=" in prev_tex or "=" in next_tex:
            return "unverified", ""
        syms = ea.free_symbols | eb.free_symbols
        same = _vanishes(ea - eb, syms) if syms else (abs((_num(ea) or 0) - (_num(eb) or 0)) < 1e-9)
        if same is None:
            return "unverified", ""
        return ("ok", "") if same else ("warning", "the expression changes value in this morph")
    d1, d2 = a[0] - a[1], b[0] - b[1]
    symbols = d1.free_symbols | d2.free_symbols
    if d2.free_symbols < d1.free_symbols:
        # Numbers were plugged into a formula (R = v^2 sin 2θ / g -> R = 20^2 sin 90° / 9.8):
        # an instantiation, not an equivalent rewrite. Its numbers are checked as a statement.
        return "unverified", ""
    if not symbols:
        return "unverified", ""   # numeric steps are checked as statements
    z1, z2 = _vanishes(d1, symbols), _vanishes(d2, symbols)
    if z1 and z2:
        return "ok", ""
    # Same equation rearranged / scaled: d1 / d2 is a nonzero constant.
    ratio_vals = []
    for p in _points(symbols):
        v1, v2 = _num(d1, p), _num(d2, p)
        if v1 is not None and v2 is not None and abs(v2) > 1e-12:
            ratio_vals.append(v1 / v2)
    if len(ratio_vals) >= 3 and all(abs(r - ratio_vals[0]) < 1e-6 * max(1, abs(ratio_vals[0])) for r in ratio_vals) \
            and abs(ratio_vals[0]) > 1e-12:
        return "ok", ""
    if len(symbols) == 1:
        sym = next(iter(symbols))
        r1, r2 = _roots(d1, sym), _roots(d2, sym)
        if r1 is not None and r2 is not None:
            if r1 == r2:
                return "ok", ""
            if r2 < r1:
                return "warning", f"solutions {_fmt_set(r1)} become {_fmt_set(r2)}: a solution is lost"
            if r1 < r2:
                return "warning", f"solutions {_fmt_set(r1)} become {_fmt_set(r2)}: a solution is added"
            return "error", f"solutions change from {_fmt_set(r1)} to {_fmt_set(r2)}"
    fwd, back = _implies(a, b, symbols), _implies(b, a, symbols)
    if back is False:
        # The new equation, used as a formula, breaks the previous one.
        return "error", "this step does not follow from the previous one"
    if fwd or back:
        return ("ok", "") if (fwd is not False and back is not False) else \
            ("warning", "the step only holds in one direction")
    if fwd is False:
        return "warning", "the step only holds in one direction"
    if z1 is not None and z2 is not None and z1 != z2:
        return ("error", "an identity turns into an equation that is not always true") if z1 else ("unverified", "")
    return "unverified", ""


def _fmt_set(roots: set) -> str:
    return "{" + ", ".join(_fmt(r) for r in sorted(roots, key=lambda c: (c.real, c.imag))) + "}"


# ---- entry points ---------------------------------------------------------------------

def verify_tex(statements: list[tuple[str, float]], steps: list[tuple[str, str, float]]) -> MathReport:
    """``statements``: (tex, first time shown); ``steps``: (from_tex, to_tex, time)."""
    report = MathReport()
    seen: set[tuple[str, str, str]] = set()
    for tex, t in statements:
        for lhs, op, rhs in split_relations(tex):
            if op not in CHECKED_RELATIONS or (lhs, op, rhs) in seen:
                continue
            seen.add((lhs, op, rhs))
            report.statements += 1
            verdict, detail = check_statement(lhs, op, rhs, tex)
            if verdict == "unverified":
                report.unverified += 1
            elif verdict in ("error", "warning"):
                report.checked += 1
                report.errors.append({"type": "math_error", "severity": "hard" if verdict == "error" else "soft",
                                      "first_t": t, "count": 1, "tex": tex,
                                      "detail": f"'{tex}' is {'false' if verdict == 'error' else 'suspicious'}: "
                                                f"{detail}"})
            elif verdict in ("ok", "identity"):
                report.checked += 1
                report.verified.append(f"{lhs} {op} {rhs}")
            # 'condition': an equation to solve, judged only as part of a derivation
    for prev, nxt, t in steps:
        report.steps += 1
        verdict, detail = check_step(prev, nxt)
        if verdict == "unverified":
            report.unverified += 1
            continue
        report.checked += 1
        if verdict == "ok":
            report.verified.append(f"{prev} => {nxt}")
        else:
            report.errors.append({"type": "derivation_error", "severity": "hard" if verdict == "error" else "soft",
                                  "first_t": t, "count": 1, "tex": nxt,
                                  "detail": f"step '{prev}' -> '{nxt}': {detail}"})
    return report


def verify_log(log: dict[str, Any]) -> MathReport:
    """Verify everything a rendered scene showed (``layout.json`` content)."""
    first: dict[str, float] = {}
    for snap in log.get("snapshots", []):
        for obj in snap["objects"]:
            tex = obj.get("tex")
            if tex and tex not in first:
                first[tex] = snap["t"]
    steps = [(d["from"], d["to"], d["t"]) for d in log.get("derivations", [])]
    return verify_tex(sorted(first.items(), key=lambda kv: kv[1]), steps)
