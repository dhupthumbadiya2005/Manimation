"""Deterministic layout repair: fix overlapping / off-screen objects without an LLM.

The layout log of a preview render lists, after every animation, the bounding
box of each on-screen object (with a stable id, see ``manim_kit.base_scene``).
From it the solver builds a small quadratic program:

    minimize   sum_i w_i (dx_i^2 + dy_i^2)          (move objects as little as possible)
    subject to every object stays inside the frame, in every snapshot
               every pair of overlapping texts is pushed apart along the axis
               where they overlap least, by at least GAP
               every pair of nearby texts that does not overlap keeps not overlapping

Objects larger than the frame are first scaled down to fit. The result is a
``{object id: (dx, dy, scale)}`` map written into the scene file as a
``layout_fix`` class attribute; ``ThemedScene`` applies it the first time each
object is used. The file stays self-contained (the fix travels with the code)
and the repair is an edit, never a rewrite.

What it cannot fix (objects redrawn by updaters, text that is too small, an
infeasible arrangement) is left to the Fixer, which then gets a shorter list.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from typing import Any

from manim_kit.layout_log import OVERLAP_RATIO
from manim_kit.zones import FRAME_HEIGHT, FRAME_WIDTH

MARGIN = 0.1          # keep this far inside the frame edge
GAP = 0.15            # space between texts pushed apart
NEAR = 1.0            # texts closer than this keep their separation
FIT = 0.97            # oversized objects are scaled to this share of the frame
BAND_WEIGHT = 4.0     # titles / captions in the TOP / BOTTOM bands are reluctant to move
LAYOUT_TYPES = ("out_of_frame", "text_overlap")

FIX_LINE = re.compile(r"^[ \t]+layout_fix = (\{.*\})[ \t]*# auto layout repair for code (\w+); do not edit[ \t]*\n",
                      re.MULTILINE)


@dataclass
class SolveResult:
    fix: dict[int, tuple[float, float, float]] = field(default_factory=dict)   # deltas only
    targeted: int = 0             # violations the program addressed
    unfixable: list[str] = field(default_factory=list)
    status: str = "ok"            # ok | nothing_to_do | infeasible | no_movable


# ---- the scene file side ------------------------------------------------------------------

def body_hash(code: str) -> str:
    return hashlib.sha256(FIX_LINE.sub("", code).encode()).hexdigest()[:10]


def read_fix(code: str) -> dict[int, tuple[float, float, float]]:
    m = FIX_LINE.search(code)
    if not m:
        return {}
    import ast
    return {int(k): tuple(float(x) for x in v) for k, v in ast.literal_eval(m.group(1)).items()}


def strip_fix(code: str) -> str:
    return FIX_LINE.sub("", code)


def drop_stale_fix(code: str) -> str:
    """Object ids follow creation order, so a fix made for other code is wrong:
    remove it when the rest of the file changed since it was computed."""
    m = FIX_LINE.search(code)
    if m and m.group(2) != body_hash(code):
        return strip_fix(code)
    return code


def write_fix(code: str, class_name: str, fix: dict[int, tuple[float, float, float]]) -> str:
    code = strip_fix(code)
    if not fix:
        return code
    m = re.search(rf"^class {re.escape(class_name)}\(.*\):[ \t]*\n", code, re.MULTILINE)
    if not m:
        return code
    body = "{" + ", ".join(f"{k}: ({v[0]:.3f}, {v[1]:.3f}, {v[2]:.3f})" for k, v in sorted(fix.items())) + "}"
    line = f"    layout_fix = {body}  # auto layout repair for code {body_hash(code)}; do not edit\n"
    return code[:m.end()] + line + code[m.end():]


def compose(old: dict, delta: dict) -> dict[int, tuple[float, float, float]]:
    """Apply ``delta`` after ``old`` (both scale about the object's own center)."""
    out = {int(k): tuple(v) for k, v in old.items()}
    for k, (dx, dy, s) in delta.items():
        ox, oy, os_ = out.get(k, (0.0, 0.0, 1.0))
        out[k] = (round(ox + dx, 3), round(oy + dy, 3), round(os_ * s, 3))
    return {k: v for k, v in out.items() if abs(v[0]) > 1e-3 or abs(v[1]) > 1e-3 or abs(v[2] - 1) > 1e-3}


# ---- geometry ---------------------------------------------------------------------

def _scaled(box: list[float], s: float, center: tuple[float, float] | None = None) -> list[float]:
    if s == 1.0:
        return box
    cx, cy = center or ((box[0] + box[1]) / 2, (box[2] + box[3]) / 2)
    return [cx + s * (box[0] - cx), cx + s * (box[1] - cx), cy + s * (box[2] - cy), cy + s * (box[3] - cy)]


def _overlap_ratio(a: list[float], b: list[float]) -> float:
    w = min(a[1], b[1]) - max(a[0], b[0])
    h = min(a[3], b[3]) - max(a[2], b[2])
    if w <= 0 or h <= 0:
        return 0.0
    smaller = min((a[1] - a[0]) * (a[3] - a[2]), (b[1] - b[0]) * (b[3] - b[2]))
    return (w * h) / smaller if smaller > 0 else 0.0


def count_layout_violations(violations: list[dict]) -> int:
    return sum(1 for v in violations if v["type"] in LAYOUT_TYPES)


# ---- the program ----------------------------------------------------------------------

def solve(log: dict[str, Any], frame_width: float = FRAME_WIDTH, frame_height: float = FRAME_HEIGHT) -> SolveResult:
    import numpy as np
    from scipy.optimize import minimize

    snapshots = log.get("snapshots", [])
    hw, hh = frame_width / 2 - MARGIN, frame_height / 2 - MARGIN
    result = SolveResult()

    tops: dict[int, list[tuple[int, dict]]] = {}     # id -> [(snapshot, top-level entry)]
    fixed_ids: set = set()
    for si, snap in enumerate(snapshots):
        for o in snap["objects"]:
            if o["is_text"] or o.get("is_background"):
                continue
            if o.get("id") is None or o.get("dynamic"):
                fixed_ids.add(o.get("id"))
            tops.setdefault(o.get("id"), []).append((si, o))
    movable = sorted(k for k in tops if k is not None and k not in fixed_ids)
    var = {oid: i for i, oid in enumerate(movable)}

    # 1. scale anything larger than the frame
    scale: dict[int, float] = {}
    for oid in movable:
        s = 1.0
        for _, o in tops[oid]:
            w, h = o["box"][1] - o["box"][0], o["box"][3] - o["box"][2]
            if w > 2 * hw:
                s = min(s, FIT * 2 * hw / w)
            if h > 2 * hh:
                s = min(s, FIT * 2 * hh / h)
        if s < 1.0:
            scale[oid] = round(s, 3)

    rows: list[np.ndarray] = []
    consts: list[float] = []
    n = len(movable)

    def add(coef: dict[int, float], const: float) -> None:
        row = np.zeros(2 * n)
        for k, c in coef.items():
            row[k] += c
        rows.append(row)
        consts.append(const)

    # 2. frame constraints (+ notes on what cannot be moved)
    for oid, entries in tops.items():
        for si, o in entries:
            x0, x1, y0, y1 = _scaled(o["box"], scale.get(oid, 1.0))
            outside = x0 < -hw - 0.05 or x1 > hw + 0.05 or y0 < -hh - 0.05 or y1 > hh + 0.05
            if oid not in var:
                if outside:
                    result.unfixable.append(f"{o['kind']} '{o['label'] or o['kind']}' is off-screen but is "
                                            f"redrawn by an updater")
                continue
            if outside:
                result.targeted += 1
            i = var[oid]
            add({2 * i: 1.0}, x0 + hw)
            add({2 * i: -1.0}, hw - x1)
            add({2 * i + 1: 1.0}, y0 + hh)
            add({2 * i + 1: -1.0}, hh - y1)

    # 3. text pairs: separate the overlapping ones, keep the nearby ones apart
    centers: dict[tuple[int, int], tuple[float, float]] = {}
    for oid, entries in tops.items():
        for si, o in entries:
            b = o["box"]
            centers[(si, oid)] = ((b[0] + b[1]) / 2, (b[2] + b[3]) / 2)
    seen_pairs: set = set()
    for si, snap in enumerate(snapshots):
        texts = [o for o in snap["objects"] if o["is_text"]]
        for ai, a in enumerate(texts):
            for b in texts[ai + 1:]:
                ia, ib = a.get("id"), b.get("id")
                if a["group"] == b["group"] or ia == ib:
                    continue
                ba = _scaled(a["box"], scale.get(ia, 1.0), centers.get((si, ia)))
                bb = _scaled(b["box"], scale.get(ib, 1.0), centers.get((si, ib)))
                ratio = _overlap_ratio(ba, bb)
                px = min(ba[1], bb[1]) - max(ba[0], bb[0])
                py = min(ba[3], bb[3]) - max(ba[2], bb[2])
                if ratio <= 0 and max(-px, -py) > NEAR:
                    continue
                if ia not in var and ib not in var:
                    if ratio > OVERLAP_RATIO:
                        result.unfixable.append(f"'{a['label']}' overlaps '{b['label']}' and neither can be moved")
                    continue
                key = (si, ia, ib, tuple(round(x, 2) for x in ba), tuple(round(x, 2) for x in bb))
                if key in seen_pairs:
                    continue
                seen_pairs.add(key)
                overlapping = ratio > 0
                if overlapping and ratio > OVERLAP_RATIO:
                    result.targeted += 1
                # axis: least penetration when overlapping, widest gap when apart
                use_x = (px < py) if overlapping else (-px > -py)
                gap = GAP if overlapping else min(GAP, max(-px if use_x else -py, 0.0))
                if use_x:
                    left, right = (ba, bb) if (ba[0] + ba[1]) < (bb[0] + bb[1]) else (bb, ba)
                    il, ir = (ia, ib) if left is ba else (ib, ia)
                    coef = {}
                    if ir in var:
                        coef[2 * var[ir]] = coef.get(2 * var[ir], 0) + 1.0
                    if il in var:
                        coef[2 * var[il]] = coef.get(2 * var[il], 0) - 1.0
                    add(coef, right[0] - left[1] - gap)
                else:
                    low, high = (ba, bb) if (ba[2] + ba[3]) < (bb[2] + bb[3]) else (bb, ba)
                    il, ih = (ia, ib) if low is ba else (ib, ia)
                    coef = {}
                    if ih in var:
                        coef[2 * var[ih] + 1] = coef.get(2 * var[ih] + 1, 0) + 1.0
                    if il in var:
                        coef[2 * var[il] + 1] = coef.get(2 * var[il] + 1, 0) - 1.0
                    add(coef, high[2] - low[3] - gap)

    if not result.targeted and not scale:
        result.status = "nothing_to_do" if not result.unfixable else "no_movable"
        return result
    if n == 0:
        result.status = "no_movable"
        return result

    A = np.array(rows) if rows else np.zeros((0, 2 * n))
    c = np.array(consts)
    weights = np.ones(2 * n)
    for oid, i in var.items():
        entry = tops[oid][0][1]
        cy = (entry["box"][2] + entry["box"][3]) / 2
        if abs(cy) > hh - 1.2 and (entry["box"][3] - entry["box"][2]) < 1.2:   # title / caption band
            weights[2 * i: 2 * i + 2] = BAND_WEIGHT
    res = minimize(lambda x: float(np.sum(weights * x * x)), np.zeros(2 * n),
                   jac=lambda x: 2 * weights * x, method="SLSQP",
                   constraints=[{"type": "ineq", "fun": lambda x: A @ x + c, "jac": lambda x: A}] if len(c) else [],
                   options={"maxiter": 300, "ftol": 1e-9})
    x = res.x
    if len(c) and float(np.min(A @ x + c)) < -1e-4:
        result.status = "infeasible"
        result.unfixable.append("no arrangement satisfies every constraint; objects need resizing or another zone")
        return result
    for oid, i in var.items():
        dx, dy = round(float(x[2 * i]), 3), round(float(x[2 * i + 1]), 3)
        s = scale.get(oid, 1.0)
        if abs(dx) > 1e-3 or abs(dy) > 1e-3 or s != 1.0:
            result.fix[oid] = (dx, dy, s)
    return result
