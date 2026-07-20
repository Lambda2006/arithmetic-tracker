#!/usr/bin/env python3
"""
Arithmetic Tracker — end-to-end pipeline (M3 -> M4 -> M5).

One entry point that takes a captured session and produces a per-line verdict
report. The stages:

    strokes.json                      (from the ink-capture prototype)
        │  M3  segment_to_image.render_segment
        ▼
    clean per-segment PNGs
        │  M4  arithmetic_check.transcribe_segment   (needs ANTHROPIC_API_KEY)
        ▼
    typed lines  [{text, type, confidence}, ...]
        │  M5  derivation.DerivationChecker
        ▼
    per-line verdicts + summary  (stdout + report.json)

Usage:
    python3 pipeline.py strokes.json          # full run (transcription needs key)
    python3 pipeline.py --lines lines.json    # skip capture+OCR, check given lines
    python3 pipeline.py --demo                # offline synthetic run (no key)

The --lines and --demo paths exercise everything except transcription, so the
orchestration is verifiable without an API key. Once your key is set and you
export a real strokes.json from the prototype, the first form runs the whole
thing on your actual handwriting.
"""

from __future__ import annotations
import os
import sys
import json

from derivation import DerivationChecker, print_trace


# --------------------------------------------------------------------------- #
#  stage: strokes -> typed lines (render + transcribe)
# --------------------------------------------------------------------------- #

def transcribe_all(strokes_path: str) -> list:
    """Render each fused segment and transcribe it; return ordered line dicts."""
    from segment_to_image import render_segment, is_noise
    from arithmetic_check import transcribe_segment

    with open(strokes_path) as fh:
        data = json.load(fh)
    segs = data.get("segments") or []
    if not segs:
        raise SystemExit("no segments in export — capture something first")

    lines = []
    for i, seg in enumerate(segs):
        strokes = seg["strokes"] if "strokes" in seg else [seg]
        if is_noise(strokes):
            print(f"  seg {i}: skipped (noise / stray mark)")
            continue
        img = render_segment(strokes, f"_seg_{i:03d}.png")[0]
        parsed = transcribe_segment(img)          # {'lines': [...]}
        for ln in parsed.get("lines", []):
            ln["segment"] = i
            ln["rows"] = seg.get("rows")
            lines.append(ln)
    return lines


# --------------------------------------------------------------------------- #
#  stage: typed lines -> verdicts (state machine) + report
# --------------------------------------------------------------------------- #

def check_and_report(lines: list, out_json: str = "report.json") -> dict:
    dc = DerivationChecker()
    results = dc.run(lines)

    print("\n---- Derivation trace ----")
    print_trace(results)

    checked = [r for r in results if r.verdict is not None]
    flagged = [r for r in checked if not r.verdict.ok]
    review = [r for r in checked if r.verdict.review]

    print("\n---- Summary ----")
    print(f"  lines total     : {len(results)}")
    print(f"  checked         : {len(checked)}")
    print(f"  valid           : {len(checked) - len(flagged)}")
    print(f"  FLAGGED         : {len(flagged)}")
    print(f"  low-confidence  : {len(review)}")

    if flagged:
        print("\n  Needs your eyes:")
        for r in flagged:
            print(f"    line {r.index+1}: {r.text!r}  (vs {r.anchor!r}) — {r.verdict.detail}")
    else:
        print("\n  No arithmetic errors detected.")

    report = {
        "summary": {
            "total": len(results), "checked": len(checked),
            "valid": len(checked) - len(flagged),
            "flagged": len(flagged), "low_confidence": len(review),
        },
        "lines": [
            {
                "index": r.index, "text": r.text, "relation": r.relation,
                "anchor": r.anchor,
                "verdict": None if r.verdict is None else {
                    "ok": r.verdict.ok, "kind": r.verdict.kind,
                    "detail": r.verdict.detail, "review": r.verdict.review,
                },
            } for r in results
        ],
    }
    with open(out_json, "w") as fh:
        json.dump(report, fh, indent=2)
    print(f"\n  Wrote {out_json}")
    return report


# --------------------------------------------------------------------------- #
#  demo: synthetic "transcription" of a captured multi-segment session
# --------------------------------------------------------------------------- #

def _demo_lines() -> list:
    """What transcribe_all() would return for a realistic page, faked offline."""
    return [
        {"text": "2x + 5 = 10y + 2", "type": "equation", "confidence": 0.95, "segment": 0},
        {"text": "10y = 2x + 3",     "type": "equation", "confidence": 0.93, "segment": 1},
        {"text": "y = (2x+3)/10",    "type": "equation", "confidence": 0.90, "segment": 2},
        {"text": "y = x/5 - 3/10",   "type": "equation", "confidence": 0.88, "segment": 3},  # flipped sign
        {"text": "--- check with x = 5 ---", "type": "annotation", "confidence": 1.0, "segment": 4},
        {"text": "x = 5", "type": "equation", "confidence": 0.97, "segment": 5, "relation": "define"},  # test value
        {"text": "y = (2*5+3)/10",   "type": "equation", "confidence": 0.85, "segment": 6},  # substitute
        {"text": "y = 13/10",        "type": "equation", "confidence": 0.9,  "segment": 7},
    ]


# --------------------------------------------------------------------------- #

def main(argv: list) -> int:
    if not argv:
        print(__doc__); return check_and_report(_demo_lines()) and 0
    if argv[0] == "--demo":
        print("Offline demo (synthetic transcription, no API key):")
        check_and_report(_demo_lines())
        return 0
    if argv[0] == "--lines":
        with open(argv[1]) as fh:
            lines = json.load(fh)
        check_and_report(lines if isinstance(lines, list) else lines["lines"])
        return 0
    # full run from a real capture
    if not os.environ.get("ANTHROPIC_API_KEY"):
        print("Note: ANTHROPIC_API_KEY not set — transcription will fail.\n"
              "Use --demo or --lines to test the rest offline.")
    lines = transcribe_all(argv[0])
    print(f"Transcribed {len(lines)} line(s) from {argv[0]}.")
    check_and_report(lines)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
