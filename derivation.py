#!/usr/bin/env python3
"""
Arithmetic Tracker — M5: derivation state machine.

The M4 checker (arithmetic_check.py) verifies a *single* step given what it
should be compared against. But a real page isn't a flat list of consecutive
pairs — it has structure. This module decides, for each new line, WHAT to
compare it against and HOW, then delegates the verdict to M4.

Relations it distinguishes:
  continue    — a rewrite/rearrangement of the current chain's anchor line.
  fresh       — a new, unrelated derivation begins; resets the anchor, no check.
  define      — introduces a new quantity (y = ...); resets anchor, no check,
                and binds it if the value is constant.
  substitute  — plugs a known binding into the anchor; checks the substitution
                arithmetic against a possibly-earlier line, not just line N-1.
  annotation  — a label / prose line ("new problem"); skipped entirely.

Two behaviours that protect trust:
  * Substitution uses the BINDING TABLE, so "y = 2^2 + 1" is checked against the
    definition "y = x^2 + 1" with x = 2 — the anchor may be several lines up.
  * After a flagged step the anchor ADVANCES to the (possibly wrong) written
    line, so a single slip is reported ONCE and doesn't cascade into flagging
    every correct manipulation below it.

Run the self-test (deterministic, no API key):
    python3 derivation.py --selftest
"""

from __future__ import annotations
import re
import sys
from dataclasses import dataclass, field
from typing import Optional

import sympy as sp

from arithmetic_check import (
    _parse, _split_eq, _is_scalar_multiple, check_step, Verdict, _expr_equal,
    check_self_identity, is_identity_claim,
)

_KNOWN_WORDS = {"sin", "cos", "tan", "cot", "sec", "csc",
                "log", "ln", "exp", "sqrt", "pi", "abs",
                # linear algebra — so matrix lines aren't mistaken for prose labels
                "matrix", "vector", "det", "trace", "transpose", "inverse",
                "eye", "zeros", "ones", "diag", "rank", "rref", "norm", "dot",
                # calculus
                "integral", "integrate", "derivative", "diff", "sum",
                "product", "limit", "lim"}


# --------------------------------------------------------------------------- #
#  small parsing helpers
# --------------------------------------------------------------------------- #

def is_annotation(text: str) -> bool:
    t = text.strip()
    if not t or t.startswith("#") or set(t) <= set("-—= "):
        return True
    # prose words (3+ letters, not a known function) mark a label even if it
    # happens to contain an '=' (e.g. "--- check with x = 5 ---").
    words = re.findall(r"[A-Za-z]+", t)
    return any(len(w) >= 3 and w.lower() not in _KNOWN_WORDS for w in words)


def symbols_of(text: str) -> set:
    try:
        if "=" in text:
            l, r = _split_eq(text)
            return set(l.free_symbols) | set(r.free_symbols)
        return set(_parse(text).free_symbols)
    except Exception:
        return set()


def lone_lhs_symbol(text: str) -> Optional[sp.Symbol]:
    """If the line is 'sym = ...' with a single symbol on the left, return it."""
    if text.count("=") != 1:
        return None
    lhs = text.split("=")[0].strip()
    try:
        e = _parse(lhs)
        return e if isinstance(e, sp.Symbol) else None
    except Exception:
        return None


def constant_binding(text: str):
    """If line is 'sym = <constant>', return (symbol, value) else None."""
    sym = lone_lhs_symbol(text)
    if sym is None:
        return None
    try:
        rhs = _parse(text.split("=")[1])
        if not rhs.free_symbols:
            return sym, rhs
    except Exception:
        pass
    return None


# --------------------------------------------------------------------------- #
#  substitution verdict (uses the binding table)
# --------------------------------------------------------------------------- #

def check_substitution(anchor: str, curr: str, bindings: dict) -> Verdict:
    try:
        if "=" in anchor and "=" in curr:
            la, ra = _split_eq(anchor)
            lc, rc = _split_eq(curr)
            f1 = (la - ra).subs(bindings)
            f2 = lc - rc
            ok = _is_scalar_multiple(f1, f2)
        else:
            f1 = _parse(anchor).subs(bindings)
            f2 = _parse(curr)
            ok = sp.simplify(f1 - f2) == 0
        detail = "substitution checks out" if ok else "substituted value doesn't match"
        return Verdict(ok=ok, kind="substitute", detail=detail)
    except Exception as e:
        return Verdict(ok=False, kind="substitute", detail=f"unparseable: {e}", review=True)


# --------------------------------------------------------------------------- #
#  standalone numeric facts
# --------------------------------------------------------------------------- #

def _is_concrete_equation(text: str) -> bool:
    """True for an equation with no free variables — a self-contained fact.

    Covers scalar arithmetic (4+2 = 5) AND concrete linear algebra
    (Matrix([[1,2],[3,4]]) + ... = Matrix([...]), det(...) = -2). These are
    verifiable on their own regardless of the surrounding derivation.
    """
    if text.count("=") != 1:
        return False
    try:
        l, r = _split_eq(text)
        return not l.free_symbols and not r.free_symbols
    except Exception:
        return False


def _check_concrete(text: str) -> Verdict:
    try:
        l, r = _split_eq(text)
        ok, detail = _expr_equal(l, r)      # matrix-aware equality
        return Verdict(ok=ok, kind="arithmetic", detail=detail)
    except Exception as e:
        return Verdict(ok=False, kind="arithmetic", detail=f"unparseable: {e}", review=True)


def _line_parses(text: str) -> bool:
    """Can this line be turned into SymPy at all?"""
    try:
        if text.count("=") == 1:
            _split_eq(text)
        elif "=" in text:
            return False                    # 0 or >1 '=' signs: can't handle
        else:
            _parse(text)
        return True
    except Exception:
        return False


# --------------------------------------------------------------------------- #
#  the state machine
# --------------------------------------------------------------------------- #

@dataclass
class StepResult:
    index: int
    text: str
    relation: str
    anchor: Optional[str]
    verdict: Optional[Verdict]   # None when the line isn't checked


@dataclass
class DerivationChecker:
    anchor: Optional[str] = None
    bindings: dict = field(default_factory=dict)
    results: list = field(default_factory=list)

    def _infer(self, text: str) -> str:
        if is_annotation(text):
            return "annotation"
        syms = symbols_of(text)
        if self.anchor is None:
            return "define" if lone_lhs_symbol(text) is not None else "fresh"
        asyms = symbols_of(self.anchor)
        # substitution: anchor uses a bound symbol, and this line has it replaced
        if self.bindings and (asyms & set(self.bindings)) and syms and syms < asyms:
            return "substitute"
        lhs = lone_lhs_symbol(text)
        if lhs is not None and lhs not in asyms:
            return "define"
        if syms.isdisjoint(asyms):
            # two concrete (variable-free) lines in a row are a compute/rewrite
            # chain (e.g. transpose(A) then its result), not a new problem.
            if not syms and not asyms:
                return "continue"
            return "fresh"
        return "continue"

    def _bind_if_const(self, text: str) -> None:
        b = constant_binding(text)
        if b:
            self.bindings[b[0]] = b[1]

    def step(self, text: str, kind: str = None, confidence: float = 1.0,
             relation: str = None) -> StepResult:
        """Process one transcribed line. `relation` overrides inference if given."""
        rel = relation or self._infer(text)
        anchor_used = self.anchor
        verdict = None

        # If a non-label line can't be parsed at all, we can't judge it — surface
        # a "review" (amber), leave the anchor untouched, and don't guess a flag.
        if rel != "annotation" and not _line_parses(text):
            v = Verdict(ok=False, kind="unparseable",
                        detail="couldn't parse this line", review=True)
            res = StepResult(len(self.results), text, "unparseable", anchor_used, v)
            self.results.append(res)
            return res

        if rel == "annotation":
            pass  # skipped, anchor unchanged
        elif rel in ("define", "fresh"):
            self._bind_if_const(text)
            self.anchor = text
        elif rel == "substitute":
            verdict = check_substitution(self.anchor, text, self.bindings)
            self._bind_if_const(text)
            self.anchor = text            # advance (cascade guard)
        else:  # continue
            if kind is None:
                kind = "equation" if ("=" in text and "=" in (self.anchor or "")) else "identity"
            verdict = check_step(self.anchor, text, kind, confidence)
            self._bind_if_const(text)
            self.anchor = text            # advance even if flagged (cascade guard)

        # A self-contained equation (scalar or concrete matrix) is always
        # verifiable on its own, so check it directly — this catches standalone
        # slips and correctly handles concrete linear algebra.
        if _is_concrete_equation(text):
            verdict = _check_concrete(text)
            if rel in ("fresh", "define"):
                rel = "arithmetic"
        # A self-contained IDENTITY claim (∫x dx = x², d/dx(x²) = 2x, an asserted
        # algebraic identity) is also verifiable on its own — even as a lone line.
        elif is_identity_claim(text, kind):
            verdict = check_self_identity(text)
            if rel in ("fresh", "define"):
                rel = "identity"

        res = StepResult(len(self.results), text, rel, anchor_used, verdict)
        self.results.append(res)
        return res

    def run(self, lines: list) -> list:
        for ln in lines:
            text = ln if isinstance(ln, str) else ln.get("text", "")
            try:
                if isinstance(ln, str):
                    self.step(ln)
                else:
                    self.step(ln.get("text"), ln.get("type"),
                              ln.get("confidence", 1.0), ln.get("relation"))
            except Exception as e:
                # Belt-and-braces: no single line may crash the whole check.
                self.results.append(StepResult(
                    len(self.results), text, "error", self.anchor,
                    Verdict(ok=False, kind="error",
                            detail=f"checker error: {e}", review=True)))
        return self.results


def print_trace(results: list) -> None:
    for r in results:
        if r.verdict is None:
            print(f"  [{r.relation:10}] {r.text:28}  (not checked)")
        else:
            v = r.verdict
            mark = "VALID" if v.ok else "FLAG "
            rev = " (review)" if v.review else ""
            print(f"  [{r.relation:10}] {r.text:28}  vs {str(r.anchor):20} "
                  f"-> {mark}{rev}: {v.detail}")


# --------------------------------------------------------------------------- #
#  self-test
# --------------------------------------------------------------------------- #

def selftest() -> int:
    fails = 0

    def run_case(title, lines, expect):
        nonlocal fails
        print(f"\n== {title} ==")
        dc = DerivationChecker()
        res = dc.run(lines)
        print_trace(res)
        checked = [r for r in res if r.verdict is not None]
        got = [(r.relation, r.verdict.ok) for r in checked]
        for (er, eok), r in zip(expect, checked):
            if r.relation != er or r.verdict.ok != eok:
                fails += 1
                print(f"  !! MISMATCH on {r.text!r}: got ({r.relation},{r.verdict.ok}) "
                      f"want ({er},{eok})")
        if len(expect) != len(checked):
            fails += 1
            print(f"  !! expected {len(expect)} checked lines, got {len(checked)}")

    # 1) Substitution chain: anchor is several lines up, resolved via bindings
    run_case("Substitution chain (binding table)",
             ["x = 2",
              "y = x^2 + 1",
              "y = 2^2 + 1",       # substitute x=2 into the y-definition
              "y = 5"],            # continue: 2^2+1 -> 5
             expect=[("substitute", True), ("continue", True)])

    # 2) Fresh problem + solving with a real error, then cascade guard
    run_case("Fresh chain, mid-error, no cascade",
             ["--- new problem ---",
              "3a + 6 = 12",       # fresh, no check
              "3a = 6",            # continue, valid
              "a = 3",             # continue, WRONG (should be a=2) -> FLAG
              "3 = a"],            # continue vs the wrong line -> VALID (no re-flag)
             expect=[("continue", True), ("continue", False), ("continue", True)])

    # 3) Identity simplification cascade guard
    run_case("Identity chain, one slip reported once",
             ["(x+1)^2",
              "x^2 + 2x + 1",      # valid
              "x^2 + 2x + 2",      # slip -> FLAG
              "2 + 2x + x^2"],     # reorder of the wrong line -> VALID
             expect=[("continue", True), ("continue", False), ("continue", True)])

    # 3b) Self-contained calculus claims (checked even as lone lines)
    run_case("Calculus identity claims",
             [{"text": "Integral(x, x) = x**2", "type": "identity"},        # WRONG -> FLAG
              {"text": "Derivative(x**2, x) = 2*x", "type": "identity"}],   # correct -> VALID
             expect=[("identity", False), ("continue", True)])

    # 4) Concrete linear algebra
    run_case("Linear algebra (concrete)",
             ["Matrix([[1,2],[3,4]]) * Matrix([[1],[1]]) = Matrix([[3],[7]])",   # valid product
              "det(Matrix([[1,2],[3,4]])) = -2",                                  # valid scalar
              "Matrix([[1,2],[3,4]]) = Matrix([[1,2,0],[3,4,0]])"],               # shape mismatch -> FLAG
             expect=[("arithmetic", True), ("continue", True), ("continue", False)])

    print(f"\n=== {'ALL CASES PASSED' if fails == 0 else f'{fails} MISMATCH(ES)'} ===")
    return fails


if __name__ == "__main__":
    if len(sys.argv) >= 2 and sys.argv[1] == "--selftest":
        sys.exit(1 if selftest() else 0)
    else:
        print(__doc__)
        sys.exit(1 if selftest() else 0)
