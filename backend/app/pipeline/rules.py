"""Fix-to-rule learning: turn repeated LLM repairs into free, deterministic rules.

Every Fixer session that ends clean is logged with its edits (``old_str`` ->
``new_str``). Each edit is generalized, when it has one of these shapes, into a
candidate rule:

- ``rename_name``  ``ShowCreation(...)``      -> ``Create(...)``
- ``rename_attr``  ``axes.get_graph(...)``    -> ``axes.plot(...)``
- ``drop_kwarg``   ``Axes(..., x_min=0)``     -> ``Axes(...)``
- ``rename_kwarg`` ``Text(..., size=30)``     -> ``Text(..., font_size=30)``

A candidate becomes a rule once ``min_support`` different scenes needed the
same repair *and* it is safe against the installed Manim (the old name really
does not exist / the keyword really is not accepted, and the new one is real).
The validator then applies the rules before any render, for free, so the same
mistake never costs an LLM call again. Rules live in ``<data_dir>/learned/``.
"""

from __future__ import annotations

import ast
import difflib
import inspect
import json
import re
import time
from dataclasses import asdict, dataclass
from functools import lru_cache
from pathlib import Path

TOKEN = re.compile(r"[A-Za-z_]\w*|\d+(?:\.\d*)?|\S")
IDENT = re.compile(r"[A-Za-z_]\w*$")


@dataclass(frozen=True)
class Rule:
    kind: str            # rename_name | rename_attr | drop_kwarg | rename_kwarg
    old: str
    new: str = ""
    call: str = ""       # for kwarg rules: the class / function / method name

    def describe(self) -> str:
        if self.kind == "drop_kwarg":
            return f"{self.call}(..., {self.old}=...) -> drop {self.old}"
        if self.kind == "rename_kwarg":
            return f"{self.call}({self.old}=...) -> {self.call}({self.new}=...)"
        if self.kind == "rename_attr":
            return f".{self.old} -> .{self.new}"
        return f"{self.old} -> {self.new}"


# ---- generalizing one edit ------------------------------------------------------------------

def _call_before(tokens: list[str], pos: int) -> str | None:
    """Name of the call whose parentheses enclose ``tokens[pos]``."""
    depth = 0
    for i in range(pos - 1, -1, -1):
        t = tokens[i]
        if t == ")":
            depth += 1
        elif t == "(":
            if depth == 0:
                return tokens[i - 1] if i > 0 and IDENT.match(tokens[i - 1]) else None
            depth -= 1
    return None


def generalize(old: str, new: str) -> list[Rule]:
    """Candidate rules for one ``str_replace`` edit; [] when it is not one of
    the supported shapes (most edits are scene-specific and stay that way)."""
    a, b = TOKEN.findall(old), TOKEN.findall(new)
    ops = [op for op in difflib.SequenceMatcher(a=a, b=b, autojunk=False).get_opcodes() if op[0] != "equal"]
    if not ops or len(ops) > 3:
        return []
    rules = []
    for tag, a0, a1, b0, b1 in ops:
        if tag == "replace" and a1 - a0 == 1 and b1 - b0 == 1 and IDENT.match(a[a0]) and IDENT.match(b[b0]):
            prev = a[a0 - 1] if a0 > 0 else ""
            nxt = a[a1] if a1 < len(a) else ""
            if prev == ".":
                rules.append(Rule("rename_attr", a[a0], b[b0]))
            elif nxt == "=" and prev in ("(", ","):
                call = _call_before(a, a0)
                if not call:
                    return []
                rules.append(Rule("rename_kwarg", a[a0], b[b0], call))
            else:
                rules.append(Rule("rename_name", a[a0], b[b0]))
        elif tag == "delete":
            span = a[a0:a1]
            # ", kw = <value>" or "kw = <value> ,"
            if span and span[0] == ",":
                kw_part = span[1:]
            elif span and span[-1] == ",":
                kw_part = span[:-1]
            else:
                return []
            if len(kw_part) < 3 or not IDENT.match(kw_part[0]) or kw_part[1] != "=":
                return []
            if kw_part[2:].count("(") != kw_part[2:].count(")"):
                return []
            call = _call_before(a, a0 + (1 if span[0] == "," else 0))
            if not call:
                return []
            rules.append(Rule("drop_kwarg", kw_part[0], "", call))
        else:
            return []
    return rules


# ---- safety against the installed Manim ---------------------------------------------------------

@lru_cache
def _manim_names() -> frozenset[str]:
    from app.pipeline.validator import known_names
    return known_names()


@lru_cache
def _all_attrs() -> frozenset[str]:
    import manim
    attrs: set[str] = set()
    for name in dir(manim):
        obj = getattr(manim, name, None)
        if isinstance(obj, type):
            attrs.update(a for a in dir(obj) if not a.startswith("_"))
    return frozenset(attrs)


def _accepted(call: str) -> set[str] | None:
    """Keyword names ``call`` accepts (a manim class, function or method), or None."""
    import manim
    obj = getattr(manim, call, None)
    targets = []
    if isinstance(obj, type):
        targets = [c.__init__ for c in obj.__mro__ if "__init__" in c.__dict__]
    elif callable(obj):
        targets = [obj]
    else:
        for name in dir(manim):
            cls = getattr(manim, name, None)
            if isinstance(cls, type) and call in cls.__dict__ and callable(cls.__dict__[call]):
                targets.append(cls.__dict__[call])
    if not targets:
        return None
    names: set[str] = set()
    for t in targets:
        try:
            names.update(p for p in inspect.signature(t).parameters if p not in ("self", "args", "kwargs"))
        except (TypeError, ValueError):
            return None
    return names


def is_safe(rule: Rule) -> bool:
    if rule.kind == "rename_name":
        known = _manim_names()
        return rule.old not in known and rule.new in known
    if rule.kind == "rename_attr":
        attrs = _all_attrs()
        return rule.old not in attrs and rule.new in attrs
    accepted = _accepted(rule.call)
    if accepted is None:
        return False
    if rule.kind == "drop_kwarg":
        return rule.old not in accepted
    if rule.kind == "rename_kwarg":
        return rule.old not in accepted and rule.new in accepted
    return False


# ---- the store ----------------------------------------------------------------------------

class RuleStore:
    def __init__(self, root: Path):
        self.root = root
        self.log_path = root / "fix_log.jsonl"
        self.rules_path = root / "rules.json"

    def record(self, scene_key: str, report: str, edits: list[tuple[str, str]], clean: bool) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        entry = {"t": time.time(), "scene": scene_key, "clean": clean, "report": report[:1500],
                 "edits": [list(e) for e in edits]}
        with self.log_path.open("a") as f:
            f.write(json.dumps(entry) + "\n")

    def learn(self, min_support: int = 2) -> list[dict]:
        """Recompute the rule set from the whole log; returns the rules."""
        if not self.log_path.exists():
            return []
        support: dict[Rule, set[str]] = {}
        for line in self.log_path.read_text().splitlines():
            entry = json.loads(line)
            if not entry["clean"]:
                continue
            for old, new in entry["edits"]:
                for rule in generalize(old, new):
                    support.setdefault(rule, set()).add(entry["scene"])
        rules = [{**asdict(r), "support": len(scenes)} for r, scenes in support.items()
                 if len(scenes) >= min_support and is_safe(r)]
        rules.sort(key=lambda r: (-r["support"], r["kind"], r["old"]))
        self.root.mkdir(parents=True, exist_ok=True)
        self.rules_path.write_text(json.dumps(rules, indent=1))
        return rules

    def load(self) -> list[Rule]:
        if not self.rules_path.exists():
            return []
        return [Rule(r["kind"], r["old"], r.get("new", ""), r.get("call", ""))
                for r in json.loads(self.rules_path.read_text())]


# ---- applying rules to code ----------------------------------------------------------------------

def _offsets(code: str) -> list[int]:
    starts, pos = [], 0
    for line in code.splitlines(keepends=True):
        starts.append(pos)
        pos += len(line)
    starts.append(pos)
    return starts


def apply_rules(code: str, rules: list[Rule]) -> tuple[str, list[str]]:
    """Apply every matching rule; returns (new code, descriptions of the changes)."""
    if not rules:
        return code, []
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return code, []
    line_start = _offsets(code)

    def pos(lineno: int, col: int) -> int:
        # ast columns are UTF-8 byte offsets; scene code is ASCII in practice
        return line_start[lineno - 1] + col

    by_kind: dict[str, dict] = {}
    for r in rules:
        by_kind.setdefault(r.kind, {})[(r.call, r.old)] = r
    edits: list[tuple[int, int, str, str]] = []   # (start, end, replacement, description)
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            r = by_kind.get("rename_name", {}).get(("", node.id))
            if r:
                edits.append((pos(node.lineno, node.col_offset), pos(node.end_lineno, node.end_col_offset),
                              r.new, f"line {node.lineno}: {r.describe()} (learned rule)"))
        elif isinstance(node, ast.Attribute):
            r = by_kind.get("rename_attr", {}).get(("", node.attr))
            if r:
                end = pos(node.end_lineno, node.end_col_offset)
                edits.append((end - len(node.attr), end, r.new, f"line {node.lineno}: {r.describe()} (learned rule)"))
        elif isinstance(node, ast.Call):
            func = node.func
            name = func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else None
            if not name:
                continue
            for kw in node.keywords:
                if kw.arg is None:
                    continue
                start = pos(kw.lineno, kw.col_offset)
                r = by_kind.get("rename_kwarg", {}).get((name, kw.arg))
                if r:
                    edits.append((start, start + len(kw.arg), r.new, f"line {kw.lineno}: {r.describe()} (learned rule)"))
                r = by_kind.get("drop_kwarg", {}).get((name, kw.arg))
                if r:
                    end = pos(kw.end_lineno, kw.end_col_offset)
                    # take the comma (and spaces) before it, or else the one after it
                    before = code[:start].rstrip()
                    if before.endswith(","):
                        start = len(before) - 1
                    else:
                        after = code[end:]
                        stripped = after.lstrip()
                        if stripped.startswith(","):
                            end += len(after) - len(stripped) + 1
                    edits.append((start, end, "", f"line {kw.lineno}: {r.describe()} (learned rule)"))
    if not edits:
        return code, []
    edits.sort(key=lambda e: e[0], reverse=True)
    last_start = len(code) + 1
    applied = []
    for start, end, text, desc in edits:
        if end > last_start:      # overlapping edits: keep the later one only
            continue
        code = code[:start] + text + code[end:]
        last_start = start
        applied.append(desc)
    return code, sorted(applied)
