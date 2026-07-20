#!/usr/bin/env python3
"""
Arithmetic Tracker — M3 -> M4 bridge: fused segments -> clean per-line images.

Consumes the ink-capture prototype's exported strokes.json (which already groups
strokes into fused `segments`) and rasterizes each segment into a tight-cropped,
high-contrast PNG (white background, black ink) — the "crisp per-line image"
the transcription layer wants. This is the handoff from segmentation (M3) to
recognition (M4): the model never sees the whole page, only one clean expression
at a time, which is the single biggest lever on OCR accuracy.

Usage:
    python3 segment_to_image.py strokes.json            # -> seg_000.png, ...
    python3 segment_to_image.py --demo                  # synth strokes -> images
"""

from __future__ import annotations
import sys
import json
import math

from PIL import Image, ImageDraw

PAD = 16          # px of white margin around the crop
SCALE = 2         # supersample factor for crisp anti-aliased strokes
MIN_W = 3.0       # base stroke width (px, pre-scale)


def _seg_bounds(strokes):
    xs, ys = [], []
    for s in strokes:
        for p in s["points"]:
            xs.append(p["x"]); ys.append(p["y"])
    return min(xs), min(ys), max(xs), max(ys)


def is_noise(strokes, min_ink=18.0, min_extent=10.0):
    """True if a segment is too small to be real math (e.g. a stray dot).

    Filters out single tiny strokes / specks so they don't become their own
    segment and trigger a spurious check. `min_ink` is total path length in px,
    `min_extent` is the diagonal of the bounding box.
    """
    total_len = 0.0
    for s in strokes:
        pts = s["points"]
        for a, b in zip(pts, pts[1:]):
            total_len += math.hypot(b["x"] - a["x"], b["y"] - a["y"])
    minx, miny, maxx, maxy = _seg_bounds(strokes)
    extent = math.hypot(maxx - minx, maxy - miny)
    return total_len < min_ink and extent < min_extent


def render_segment(strokes, out_path):
    """Rasterize one segment's strokes to a tight-cropped PNG."""
    minx, miny, maxx, maxy = _seg_bounds(strokes)
    w = int((maxx - minx) + 2 * PAD)
    h = int((maxy - miny) + 2 * PAD)
    W, H = max(w, 1) * SCALE, max(h, 1) * SCALE
    img = Image.new("RGB", (W, H), "white")
    dr = ImageDraw.Draw(img)

    def tx(p):
        return ((p["x"] - minx + PAD) * SCALE, (p["y"] - miny + PAD) * SCALE)

    for s in strokes:
        pts = s["points"]
        if len(pts) == 1:
            x, y = tx(pts[0]); r = MIN_W * SCALE / 2
            dr.ellipse([x - r, y - r, x + r, y + r], fill="black")
            continue
        for a, b in zip(pts, pts[1:]):
            pw = MIN_W * (0.5 + (a.get("p", 0.5))) * SCALE
            dr.line([tx(a), tx(b)], fill="black", width=max(1, int(pw)), joint="curve")

    img = img.resize((max(w, 1), max(h, 1)), Image.LANCZOS)  # downsample = anti-alias
    img.save(out_path)
    return out_path, (w, h)


def render_file(path):
    with open(path) as fh:
        data = json.load(fh)
    segs = data.get("segments") or data.get("strokes")
    if not segs:
        raise SystemExit("no segments found in export")
    made = []
    for i, seg in enumerate(segs):
        strokes = seg["strokes"] if "strokes" in seg else [seg]
        out, size = render_segment(strokes, f"seg_{i:03d}.png")
        rows = seg.get("rows", "?")
        fused = seg.get("fused", False)
        made.append(out)
        print(f"  {out}  rows={rows} fused={fused} size={size[0]}x{size[1]}px "
              f"strokes={len(strokes)}")
    print(f"\nRendered {len(made)} segment image(s).")
    return made


# --------------------------------------------------------------------------- #
#  Demo: synthesize strokes so the renderer is verifiable without a capture
# --------------------------------------------------------------------------- #

def _line(x0, y0, x1, y1, n=24, p=0.6):
    return {"points": [{"x": x0 + (x1 - x0) * t / n,
                        "y": y0 + (y1 - y0) * t / n, "p": p}
                       for t in range(n + 1)]}


def _demo_data():
    # Two synthetic "segments": a single-row line and a fused fraction block.
    seg_line = {"rows": [0], "fused": False, "strokes": [
        _line(60, 40, 110, 40),                         # a bar-ish glyph
        _line(130, 25, 130, 55), _line(120, 40, 140, 40),  # a plus
        _line(160, 25, 185, 55), _line(185, 25, 160, 55),  # an x
    ]}
    seg_frac = {"rows": [2, 3], "fused": True, "strokes": [
        _line(60, 175, 95, 175),                        # numerator glyph
        _line(55, 200, 130, 200),                       # fraction bar (wide/flat)
        _line(60, 225, 95, 225), _line(110, 210, 110, 240),  # denominator
    ]}
    return {"meta": {"demo": True}, "segments": [seg_line, seg_frac]}


def demo():
    with open("strokes_demo.json", "w") as fh:
        json.dump(_demo_data(), fh)
    print("Wrote strokes_demo.json, rendering:")
    return render_file("strokes_demo.json")


if __name__ == "__main__":
    if len(sys.argv) >= 2 and sys.argv[1] == "--demo":
        demo()
    elif len(sys.argv) >= 2:
        render_file(sys.argv[1])
    else:
        print(__doc__)
