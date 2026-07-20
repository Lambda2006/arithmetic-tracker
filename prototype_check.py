#!/usr/bin/env python3
"""
Prototype loop WITHOUT an API key — Claude does the transcription.

Instead of the server calling the Anthropic API to read your handwriting, this
splits the pipeline at the transcription seam so a human/Claude fills that step
in. Great for prototyping: no key, no cost, and it isolates reader errors from
checker errors.

Workflow:
  1) Export strokes.json from the canvas (the ⭳ button), then:
         python prototype_check.py strokes.json
     -> renders each real segment to  segments/seg_###.png
     -> writes  segments/transcribe_me.json  (blank "text" fields to fill in)

  2) Look at the images, type what's literally written into each "text"
     (faithfully — do NOT fix errors), then:
         python prototype_check.py strokes.json segments/transcribe_me.json
     -> runs the derivation checker and prints per-line verdicts.

Set "type" to "equation" for L=R lines or "identity" for expression rewrites.
"""

from __future__ import annotations
import os
import sys
import json

from segment_to_image import render_segment, is_noise
from derivation import DerivationChecker, print_trace


def render(strokes_path: str) -> None:
    data = json.load(open(strokes_path))
    segs = data.get("segments") or []
    os.makedirs("segments", exist_ok=True)
    template = []
    kept = 0
    for i, seg in enumerate(segs):
        strokes = seg.get("strokes", [])
        if is_noise(strokes):
            print(f"  seg {i}: skipped (noise / stray mark)")
            continue
        out = os.path.join("segments", f"seg_{i:03d}.png")
        render_segment(strokes, out)
        template.append({"segment": i, "rows": seg.get("rows"),
                         "text": "", "type": "equation", "confidence": 1.0})
        print(f"  seg {i}: rows={seg.get('rows')} -> {out}")
        kept += 1
    path = os.path.join("segments", "transcribe_me.json")
    json.dump(template, open(path, "w"), indent=2)
    print(f"\nWrote {path} with {kept} blank line(s). Fill in each \"text\", then re-run "
          f"with that file as the 2nd argument.")


def check(lines_path: str) -> None:
    lines = json.load(open(lines_path))
    lines = [l for l in lines if l.get("text", "").strip()]
    if not lines:
        print("No transcribed text yet — fill in the \"text\" fields first.")
        return
    results = DerivationChecker().run(lines)
    print("\n---- Verdicts ----")
    print_trace(results)
    flags = [r for r in results if r.verdict and not r.verdict.ok]
    print("\n---- Summary ----")
    print(f"  checked : {sum(1 for r in results if r.verdict)}")
    print(f"  FLAGGED : {len(flags)}")
    for r in flags:
        print(f"    line {r.index+1}: {r.text!r} — {r.verdict.detail}")
    if not flags:
        print("  No errors detected.")


if __name__ == "__main__":
    if len(sys.argv) == 2:
        render(sys.argv[1])
    elif len(sys.argv) == 3:
        check(sys.argv[2])
    else:
        print(__doc__)
