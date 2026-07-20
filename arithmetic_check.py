#!/usr/bin/env python3
"""
Arithmetic Tracker — M4 core: hardened checker + transcription interface.

Two halves, mirroring the design:
  * transcribe_segment()  — the FUZZY half. Sends a per-line image to a vision
    model with strict "read faithfully, never correct" instructions and asks it
    to emit typed claims. Requires ANTHROPIC_API_KEY; never invoked by the tests.
  * check_step()          — the EXACT half. Hands each claim to SymPy, which
    delivers the verdict. The model never judges correctness; it only reads.

The key hardening over the original POC is CLAIM-TYPING:
  - identity step  : an expression rewrite. valid iff simplify(prev - curr) == 0
  - equation step  : an equation-solving move. valid iff the two equations have
                     the same solution set (their residuals are nonzero scalar
                     multiples of each other).
Confusing the two is what falsely flags a correct first line like "10x+1 = 11x".

Run the deterministic self-test (no API key, no image):
    python3 arithmetic_check.py --selftest
"""

from __future__ import annotations
import os
import sys
import json
import base64
from dataclasses import dataclass, field
from typing import Optional

import sympy as sp
from sympy.parsing.sympy_parser import (
    parse_expr, standard_transformations, implicit_multiplication_application,
    convert_xor,
)

TRANSFORMS = standard_transformations + (
    implicit_multiplication_application, convert_xor,
)

MODEL = os.environ.get("MODEL", "claude-opus-4-8")   # accuracy ceiling; override in .env


# --------------------------------------------------------------------------- #
#  EXACT HALF — SymPy verdicts
# --------------------------------------------------------------------------- #

def _log10(*args):
    """Bare `log` means base-10 (engineering convention); `log(a, b)` stays explicit."""
    return sp.log(args[0], 10) if len(args) == 1 else sp.log(*args)


# 'log' -> base 10, 'ln' -> natural log, plus linear-algebra names.
_LOCALS = {
    "log": _log10, "ln": sp.log, "e": sp.E,
    "Matrix": sp.Matrix, "matrix": sp.Matrix, "vector": sp.Matrix,
    "det": lambda m: sp.Matrix(m).det(),
    "trace": lambda m: sp.Matrix(m).trace(),
    "transpose": lambda m: sp.Matrix(m).T,
    "inverse": lambda m: sp.Matrix(m).inv(),
    "eye": sp.eye, "zeros": sp.zeros, "ones": sp.ones, "diag": sp.diag,
    # calculus
    "Integral": sp.Integral, "integrate": sp.integrate,
    "Derivative": sp.Derivative, "diff": sp.diff,
    "Sum": sp.Sum, "Product": sp.Product, "Limit": sp.Limit,
}


_SUPERSCRIPT = {"⁰": "0", "¹": "1", "²": "2", "³": "3", "⁴": "4",
                "⁵": "5", "⁶": "6", "⁷": "7", "⁸": "8", "⁹": "9"}
_SUPER_RE = __import__("re").compile("[" + "".join(_SUPERSCRIPT) + "]+")


def _normalize(s: str) -> str:
    """Map common Unicode math glyphs to ASCII so SymPy can parse them.

    A faithful transcription may emit '−' (minus), '×'/'·' (times), or a
    superscript like 'x²'. Without this, those are 'invalid syntax' errors.
    """
    for a, b in (("−", "-"), ("–", "-"), ("—", "-"),   # minus / dashes
                 ("×", "*"), ("·", "*"), ("∙", "*"),   # times
                 ("÷", "/"), ("⁄", "/"),               # divide
                 ("＝", "="), ("∗", "*")):
        s = s.replace(a, b)
    # superscripts: x²  ->  x**2 ,  x²³ -> x**23
    s = _SUPER_RE.sub(lambda m: "**" + "".join(_SUPERSCRIPT[c] for c in m.group(0)), s)
    return s


def _parse(expr: str) -> sp.Expr:
    """Parse a human-written math string into a SymPy expression."""
    e = parse_expr(_normalize(expr), transformations=TRANSFORMS,
                   local_dict=_LOCALS, evaluate=True)
    if isinstance(e, (list, tuple)):     # bare [[1,2],[3,4]] -> a Matrix
        e = sp.Matrix(e)
    return e


def _split_eq(s: str):
    """Split 'L = R' into (L, R) SymPy expressions."""
    s = _normalize(s)
    if s.count("=") != 1:
        raise ValueError(f"expected exactly one '=' in equation: {s!r}")
    lhs, rhs = s.split("=")
    return _parse(lhs), _parse(rhs)


def _is_matrix(e) -> bool:
    return isinstance(e, sp.MatrixBase)


def _expr_equal(L, R):
    """Equality check that works for scalars AND matrices/vectors.

    Returns (ok, detail). Handles shape mismatch and matrix-vs-scalar without
    raising, so linear-algebra lines are verified instead of crashing.
    """
    lm, rm = _is_matrix(L), _is_matrix(R)
    if lm and rm:
        if L.shape != R.shape:
            return False, f"shapes differ: {L.shape} vs {R.shape}"
        D = sp.simplify(L - R)
        ok = all(e == 0 for e in D)
        return ok, "matrices match" if ok else "matrix entries differ"
    if lm or rm:
        return False, "matrix vs scalar mismatch"
    ok = sp.simplify(L - R) == 0
    return ok, "equal" if ok else f"{L} ≠ {R}"


_CALC_OPS = (sp.Integral, sp.Derivative, sp.Sum, sp.Product, sp.Limit)


def _has_calculus(*exprs) -> bool:
    return any(e.has(*_CALC_OPS) for e in exprs)


def _identity_holds(l, r):
    """Does the equation L = R hold as a self-contained identity? (calculus-aware)"""
    # Indefinite integral: the OTHER side must be an antiderivative of the
    # integrand — verified by differentiating, which correctly ignores '+ C'.
    for a, b in ((l, r), (r, l)):
        if isinstance(a, sp.Integral) and all(len(lim) == 1 for lim in a.limits):
            var = a.variables[0]
            ok = sp.simplify(sp.diff(b, var) - a.function) == 0
            got = sp.simplify(sp.diff(b, var))
            return ok, ("antiderivative checks out" if ok
                        else f"d/d{var} of the result is {got}, not {a.function}")
    # Otherwise evaluate any derivatives/sums/limits and compare (matrix-aware).
    return _expr_equal(sp.simplify(l.doit()), sp.simplify(r.doit()))


def check_self_identity(text: str) -> "Verdict":
    """Verify a single 'L = R' line asserts a true identity (∫, d/dx, Σ, ...)."""
    try:
        l, r = _split_eq(text)
        ok, detail = _identity_holds(l, r)
        return Verdict(ok=ok, kind="identity", detail=detail)
    except Exception as e:
        return Verdict(ok=False, kind="identity", detail=f"unparseable: {e}", review=True)


def is_identity_claim(text: str, kind: str = None) -> bool:
    """A self-contained equation that asserts an identity we can check standalone.

    True when the line is tagged 'identity' or is a computation (integral,
    derivative, sum, limit) — but NOT a plain equation being *solved* (3a = 6),
    which is only meaningful relative to the rest of the derivation.
    """
    if text.count("=") != 1:
        return False
    try:
        l, r = _split_eq(text)
    except Exception:
        return False
    if not (l.free_symbols or r.free_symbols):
        return False                     # concrete: handled by the concrete check
    return kind == "identity" or _has_calculus(l, r)


def _is_scalar_multiple(f1: sp.Expr, f2: sp.Expr) -> bool:
    """True iff f1 and f2 define the same zero set (nonzero constant ratio)."""
    f1, f2 = sp.simplify(f1), sp.simplify(f2)
    if f1 == 0 and f2 == 0:
        return True
    if f1 == 0 or f2 == 0:
        return False
    ratio = sp.cancel(f1 / f2)
    return len(ratio.free_symbols) == 0 and ratio != 0


def _equation_relation(f1: sp.Expr, f2: sp.Expr):
    """Classify how two equation-residuals relate.

    Returns (ok, conditional, note, factor):
      - constant nonzero ratio      -> exact equivalence (a pure rearrangement)
      - one is a polynomial-factor   -> valid step, but both sides were multiplied
        multiple of the other           or divided by a variable factor, which can
                                        add/drop the roots of that factor
        (e.g. ax = 2x -> a = 2 cancels x, dropping the x = 0 branch)
      - otherwise                    -> genuine mismatch (flag)
    """
    f1, f2 = sp.expand(f1), sp.expand(f2)
    if f1 == 0 and f2 == 0:
        return True, False, "both trivial", None
    if f1 == 0 or f2 == 0:
        return False, False, "solution sets differ", None
    ratio = sp.cancel(f1 / f2)
    if ratio == 0:
        return False, False, "solution sets differ", None
    num, den = sp.fraction(sp.together(ratio))
    n_const = len(num.free_symbols) == 0
    d_const = len(den.free_symbols) == 0
    if n_const and d_const:
        return True, False, "same solution set", None
    if d_const:                       # f1 = (num/den) * f2  -> divided by `num`
        factor = sp.simplify(num)
        return True, True, f"valid — assumes {factor} ≠ 0 (both sides divided/multiplied by it)", factor
    if n_const:                       # f2 = (den/num) * f1  -> multiplied by `den`
        factor = sp.simplify(den)
        return True, True, f"valid — assumes {factor} ≠ 0 (both sides divided/multiplied by it)", factor
    return False, False, "solution sets differ", None


def _same_solution_set_by_solving(l1, r1, l2, r2):
    """Fallback for transcendental steps (take ln/exp/etc. of both sides).

    The algebraic ratio test only sees polynomial rearrangements. When it says
    'differ', actually SOLVE both single-variable equations and compare solution
    sets — this rescues valid moves like  e^x = 2/5  ->  x = ln(2/5).
    Returns True (same), or None (couldn't decide — leave the flag as is).
    Never returns False, so it can only upgrade a flag to valid, never the reverse.
    """
    syms = (l1 - r1).free_symbols | (l2 - r2).free_symbols
    if len(syms) != 1:
        return None                      # multivariable: don't risk it
    x = next(iter(syms))
    try:
        s1 = sp.solveset(sp.Eq(l1, r1), x, domain=sp.S.Reals)
        s2 = sp.solveset(sp.Eq(l2, r2), x, domain=sp.S.Reals)
        if isinstance(s1, sp.FiniteSet) and isinstance(s2, sp.FiniteSet):
            return sp.simplify(s1 - s2) == sp.EmptySet and sp.simplify(s2 - s1) == sp.EmptySet
    except Exception:
        return None
    return None


@dataclass
class Verdict:
    ok: bool
    kind: str            # 'identity' | 'equation'
    detail: str
    review: bool = False    # True when transcription confidence was low
    conditional: bool = False  # valid only away from a variable factor's zeros


def check_step(prev: str, curr: str, kind: str,
               confidence: float = 1.0, conf_threshold: float = 0.6) -> Verdict:
    """Verify that `curr` follows from `prev` under the given step `kind`."""
    review = confidence < conf_threshold
    try:
        if kind == "identity":
            # an expression rewrite: prev and curr should be equal (matrix-aware)
            ok, detail = _expr_equal(_parse(prev), _parse(curr))
            return Verdict(ok=ok, kind=kind, detail=detail, review=review)
        elif kind == "equation":
            l1, r1 = _split_eq(prev)
            l2, r2 = _split_eq(curr)
            if any(_is_matrix(x) for x in (l1, r1, l2, r2)):
                # matrix EQUATION-solving (e.g. A x = b -> x = ...) isn't something
                # we can verify reliably; surface as review rather than a wrong flag.
                # Concrete matrix equalities are handled as standalone facts upstream.
                return Verdict(ok=False, kind=kind, review=True,
                               detail="matrix equation step not verified")
            ok, conditional, detail, _ = _equation_relation(l1 - r1, l2 - r2)
            if not ok and _same_solution_set_by_solving(l1, r1, l2, r2) is True:
                ok, detail = True, "same solution set (verified by solving)"
            return Verdict(ok=ok, kind=kind, detail=detail,
                           review=review, conditional=conditional)
        else:
            raise ValueError(f"unknown step kind: {kind!r}")
    except Exception as e:  # parsing/other failure -> can't verdict, send to review
        return Verdict(ok=False, kind=kind, detail=f"unparseable: {e}", review=True)
    return Verdict(ok=ok, kind=kind, detail=detail, review=review)


# --------------------------------------------------------------------------- #
#  FUZZY HALF — transcription (guarded; only runs with a key)
# --------------------------------------------------------------------------- #

TRANSCRIBE_SYSTEM = (
    "You transcribe handwritten math into structured claims for a SymPy checker. "
    "The reading is the ONLY thing that can go wrong here, so be meticulous.\n\n"
    "RULES\n"
    "1. Transcribe EXACTLY what is written. Never fix, complete, or normalize an "
    "error. If a sign, term, or digit looks wrong, transcribe it wrong.\n"
    "2. Output one claim per written line, even if several lines share one image.\n"
    "3. Tag each line's type:\n"
    "   - 'equation'  : a line 'L = R' being solved/rearranged.\n"
    "   - 'identity'  : an expression rewritten into an equal expression.\n"
    "4. Confidence 0.0-1.0 for the READING. If ANY small mark is ambiguous "
    "(see below), lower it below 0.6 so the checker routes it to review instead "
    "of trusting a guess.\n\n"
    "TINY MARKS CARRY FULL MATHEMATICAL WEIGHT — look for them explicitly and "
    "never drop them:\n"
    "  - negative/minus signs (a leading '-' is easy to miss)\n"
    "  - a repeating-decimal bar/overline: write the EXACT value as a fraction, "
    "e.g. 2.3-with-a-bar over the 3  ->  '7/3'. A decimal with NO bar stays literal.\n"
    "  - vector arrows, hats, primes ('), and dots (derivatives): keep them.\n"
    "  - subscripts vs superscripts: 'x_1' is a variable, 'x^2' is a power.\n\n"
    "OUTPUT FORMAT — must be SymPy-parseable text:\n"
    "  - powers use '**'  (x^2 -> 'x**2'); multiplication is explicit '*' where "
    "needed; fractions use '/'.\n"
    "  - functions: 'sqrt(...)', 'exp(...)'; 'e^x' -> 'exp(x)'. Natural log is "
    "'ln(...)'; base-10 log is 'log(...)'.\n"
    "  - exact rationals, not rounded decimals, unless a rounded decimal is "
    "literally what was written.\n"
    "  - matrices/vectors: 'Matrix([[a, b], [c, d]])'; a column vector is "
    "'Matrix([a, b, c])'. Operations: + - *, transpose(M), det(M), trace(M), "
    "inverse(M) or M**-1. Preserve the exact entries.\n"
    "  - calculus: an indefinite integral '∫ f dx' -> 'Integral(f, x)'; a "
    "definite one -> 'Integral(f, (x, a, b))'; a derivative 'd/dx f' -> "
    "'Derivative(f, x)'; a sum -> 'Sum(f, (k, a, b))'; a limit -> "
    "'Limit(f, x, a)'. Keep them UNEVALUATED so the checker can verify the step.\n\n"
    "Return JSON: {\"lines\": [{\"text\": str, \"type\": \"equation|identity\", "
    "\"confidence\": float}]}."
)


class TranscriptionError(RuntimeError):
    """Raised when the reader can't produce a transcription. Carries a clear
    message so the caller can surface WHY instead of a bare 500."""


def transcribe_segment(image_path: str, model: str = MODEL) -> dict:
    """Send one segment image to the vision model; return {'lines': [...]}."""
    try:
        import anthropic
    except ImportError:
        raise TranscriptionError(
            "the 'anthropic' package isn't installed in this environment — "
            "run: python -m pip install anthropic")
    if not os.environ.get("ANTHROPIC_API_KEY"):
        raise TranscriptionError("ANTHROPIC_API_KEY is not set (check your .env)")

    with open(image_path, "rb") as fh:
        b64 = base64.standard_b64encode(fh.read()).decode()
    media = "image/png" if image_path.lower().endswith("png") else "image/jpeg"

    try:
        client = anthropic.Anthropic()
        msg = client.messages.create(
            model=model, max_tokens=1024, system=TRANSCRIBE_SYSTEM,
            messages=[{"role": "user", "content": [
                {"type": "image", "source": {"type": "base64",
                 "media_type": media, "data": b64}},
                {"type": "text", "text": "Transcribe this handwritten working."},
            ]}],
        )
    except Exception as e:                       # auth, model access, network, rate limit
        raise TranscriptionError(f"model call failed ({type(e).__name__}): {e}")

    text = "".join(b.text for b in msg.content if b.type == "text")
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end == -1:
        raise TranscriptionError(f"model did not return JSON: {text[:200]!r}")
    try:
        return json.loads(text[start:end + 1])
    except json.JSONDecodeError as e:
        raise TranscriptionError(f"could not parse model JSON: {e}")


def check_lines(lines: list[dict]) -> list[Verdict]:
    """Check each consecutive pair of transcribed lines."""
    out = []
    for i in range(1, len(lines)):
        prev, curr = lines[i - 1], lines[i]
        kind = curr.get("type", "identity")
        out.append(check_step(prev["text"], curr["text"], kind,
                              confidence=min(prev.get("confidence", 1.0),
                                             curr.get("confidence", 1.0))))
    return out


def run_pipeline(image_path: str) -> None:
    data = transcribe_segment(image_path)
    print(f"Read {len(data['lines'])} line(s) from {image_path}:")
    for ln in data["lines"]:
        print(f"  [{ln['type']:8}] {ln['text']}   (conf {ln.get('confidence',1):.2f})")
    for i, v in enumerate(check_lines(data["lines"]), 1):
        _emit(f"step {i}", v)


# --------------------------------------------------------------------------- #
#  SELF-TEST — deterministic core, no key, no image
# --------------------------------------------------------------------------- #

def _emit(label: str, v: Verdict) -> None:
    mark = ("[NOTE] " if v.conditional else "[VALID]") if v.ok else "[FLAG] "
    if v.review:
        mark += " (review: low confidence read)"
    print(f"  {mark:40} {label}: {v.detail}")


def selftest() -> int:
    print("=== Deterministic self-test (SymPy only, no API) ===\n")
    failures = 0

    def expect(name, v: Verdict, want_ok: bool):
        nonlocal failures
        status = "PASS" if v.ok == want_ok else "FAIL"
        if status == "FAIL":
            failures += 1
        print(f"[{status}] {name}")
        _emit(name, v)

    print("-- Regression: your two real handwriting samples --")
    # Image 1 — equation solving, entirely correct
    expect("Image1 step1  10x+1=11x -> 1=11x-10x",
           check_step("10x+1=11x", "1=11x-10x", "equation"), True)
    expect("Image1 step2  1=11x-10x -> x=1",
           check_step("1=11x-10x", "x=1", "equation"), True)
    # Image 2 — correct until the last line (flipped sign)
    expect("Image2 step1  2x+5=10y+2 -> 10y=2x+3",
           check_step("2x+5=10y+2", "10y=2x+3", "equation"), True)
    expect("Image2 step2  10y=2x+3 -> y=(2x+3)/10",
           check_step("10y=2x+3", "y=(2x+3)/10", "equation"), True)
    expect("Image2 step3  y=(2x+3)/10 -> y=x/5-3/10  (FLIPPED SIGN)",
           check_step("y=(2x+3)/10", "y=x/5-3/10", "equation"), False)

    print("\n-- Why claim-typing matters --")
    # Same correct first line, mis-typed as an identity -> false alarm
    expect("MIS-TYPED 10x+1=11x as identity (should NOT be trusted)",
           check_step("10x+1", "11x", "identity"), False)  # correctly 'invalid' AS an identity
    print("     ^ that 'flag' is the false positive the equation-typing above avoids.\n")

    print("-- Synthetic identity checks --")
    expect("dropped sign  x^2-4  vs  x^2+4",
           check_step("(x-2)(x+2)", "x^2+4", "identity"), False)
    expect("bad arithmetic  6*9 -> 56",
           check_step("6*9", "56", "identity"), False)
    expect("valid non-obvious  sin^2 x + cos^2 x -> 1",
           check_step("sin(x)**2 + cos(x)**2", "1", "identity"), True)
    expect("valid expansion  (2x+3)/10 -> x/5 + 3/10",
           check_step("(2x+3)/10", "x/5 + 3/10", "identity"), True)

    print("\n-- Low-confidence read still verdicts, but flags for review --")
    v = check_step("x/5 + 3/10", "(2x+3)/10", "identity", confidence=0.4)
    _emit("messy-but-correct, conf 0.40", v)

    print(f"\n=== {'ALL EXPECTATIONS MET' if failures == 0 else f'{failures} FAILURE(S)'} ===")
    return failures


if __name__ == "__main__":
    if len(sys.argv) >= 2 and sys.argv[1] == "--selftest":
        sys.exit(1 if selftest() else 0)
    elif len(sys.argv) >= 2:
        run_pipeline(sys.argv[1])   # image path -> transcribe + check (needs key)
    else:
        print(__doc__)
        sys.exit(selftest() and 1 or 0)
