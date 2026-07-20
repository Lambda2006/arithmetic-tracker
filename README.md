# Arithmetic Tracker

A "second pair of eyes" for hand-derivations. You write math on a canvas; a few seconds after you finish a line, it quietly checks that the line follows from the one above it and flags simple slips — dropped or flipped signs, missing terms, bad arithmetic, invalid algebra. It does **not** grade your method, choose an approach, or solve the problem for you. It only asks: *does each step follow from the last?*

## Quick start — you only paste a key

1. Copy `.env.example` to `.env` (the run script does this for you the first time).
2. Open `.env` and paste your Anthropic API key after `ANTHROPIC_API_KEY=`. Get one at <https://console.anthropic.com/settings/keys>.
3. Run it:
   - **Windows:** double-click `run.bat` (or run it in a terminal).
   - **macOS / Linux:** `./run.sh`
4. Open <http://127.0.0.1:8000> and start writing.

The first run creates a virtual environment and installs dependencies; after that it just starts. No database setup is required — it uses a local SQLite file unless you add Supabase credentials.

## Deploying (Render)

To put it online behind a password, see **`DEPLOY.md`**. In short: push to GitHub, create a Render Blueprint from `render.yaml`, and set two secrets (`ANTHROPIC_API_KEY`, `APP_PASSWORD`). The app runs as one long-lived Flask process (a container host, not serverless), so the live-editing model works unchanged. Without `APP_PASSWORD` set there's no gate — that's the local-dev default.

## How it works

The design deliberately splits a fuzzy step from an exact one, so the trustworthy part never depends on the model's judgement:

```
ink → segment → clean image → TRANSCRIBE (model, "never correct") → CHECK (SymPy) → flag
                                    fuzzy, isolated              exact, deterministic
```

- **Capture & trigger.** Pen strokes are captured on a ruled canvas. A check fires when you advance to a new row, or after a short idle pause (whichever comes first).
- **Segmentation.** Strokes bin into rows; tall constructs (matrices, integrals) and fractions fuse their rows into one block so they're read together, not as separate lines. Stray specks are filtered out.
- **Transcription.** Each block is rendered to a crisp image and read into symbolic form with strict "transcribe exactly, never fix an error" instructions — the direct defense against the model silently correcting your mistake.
- **Checking.** A computer algebra system (SymPy) delivers every verdict. Identity steps are checked with `simplify(prev − curr) == 0`; equation steps by comparing solution sets. Dividing/multiplying both sides by a variable is accepted with a caveat (`assumes x ≠ 0`) rather than falsely flagged.
- **Structure.** A state machine tracks the derivation: continuations, fresh problems, definitions, and substitutions (via a binding table, so `y = 2² + 1` is checked against `y = x² + 1` with `x = 2`). After a flagged step it re-anchors, so one slip is reported once instead of cascading.
- **Flags & feedback.** Verdicts appear as non-blocking margin markers you can dismiss; marking one a false alarm is stored as feedback for tuning.

## Files

| File | Role |
|------|------|
| `server.py` | Flask backend: serves the app, runs the checker, persists results. Auto-loads `.env`. |
| `static/index.html` | The ink-capture canvas + flag UI (single file). |
| `segment_to_image.py` | Ink segments → clean per-line images; noise filter. |
| `arithmetic_check.py` | Transcription interface + SymPy verdicts (claim-typed). |
| `derivation.py` | Derivation state machine (relations, bindings, cascade guard). |
| `pipeline.py` | CLI: run a captured `strokes.json` end to end (`--demo` works offline). |
| `schema.sql` | Supabase/Postgres schema (used only if you add Supabase creds). |

## Testing without the app

Every deterministic piece self-tests with no key:

```bash
python3 arithmetic_check.py --selftest    # SymPy verdicts + claim-typing
python3 derivation.py --selftest          # state machine (continue/fresh/substitute)
python3 pipeline.py --demo                # full chain on synthetic lines
```

## Cloud persistence (optional)

To store sessions in Supabase instead of the local file: create a project, run `schema.sql` in its SQL editor, and put `SUPABASE_URL` / `SUPABASE_KEY` in `.env` (also `pip install supabase`). Row-level security scopes every row to the signed-in user.

## The one thing to measure

The whole product hinges on transcription accuracy **on your handwriting** — everything downstream is deterministic and verified. Write 15–20 real problems (include some with deliberate slips) and watch for two failure modes: a real error it *misses* (transcription smoothed it over — the fatal one), and correct work it *flags* (misread — the fixable one). That ratio tells you whether it's trustworthy, and which model tier you can afford (`MODEL` in `.env`).

## Known issues & conventions

- **Transcription is the accuracy ceiling.** The checker is deterministic and verified; the only thing that can produce a wrong verdict is the model misreading your handwriting. Prototype without a key using `prototype_check.py` (Claude reads the images), which separates reader errors from checker errors.
- **Tiny marks are the reader's weak point.** Repeating-decimal bars, minus signs, vector arrows, hats, primes, and derivative dots carry full mathematical weight but are easy for a vision model to drop. The transcription prompt now calls these out explicitly and is told to lower its confidence when a mark is ambiguous (which routes the line to a "review" flag instead of a wrong verdict). Repeating decimals are converted to exact fractions (`2.3̄ → 7/3`).
- **Uncertain ≠ wrong.** Anything the checker can't actually evaluate — a low-confidence read, or a line it couldn't parse (odd glyphs, malformed transcription) — surfaces as amber **review**, never a red **flag**. A red flag always means "the math is genuinely inconsistent," so it stays trustworthy. Unicode math (`x²`, `−`, `×`, `÷`) is normalized to ASCII before parsing, so those parse rather than erroring.
- **`log` means base‑10, `ln` means natural log.** Engineering convention. A bare `log` in your writing is read as base‑10.
- **Linear algebra is supported for concrete matrices.** Matrix/vector arithmetic, products, `det`, `trace`, `transpose`, `inverse`, shape checks, and matrix-vs-scalar mismatches are all verified (write matrices as `Matrix([[a, b], [c, d]])`). What's *not* verified: abstract symbolic matrix identities over un-instantiated matrices (e.g. `(A+B)ᵀ = Aᵀ + Bᵀ` with `A`, `B` as bare symbols) and matrix *equation-solving* (`A x = b → x = A⁻¹ b`); those surface as "review" rather than a confident verdict.
- **Self-contained claims and calculus are checked standalone.** A lone line that asserts an identity — `∫x dx = x²/2 + C`, `d/dx(x²) = 2x`, `sin²x + cos²x = 1` — is verified on its own, not just against the line above it (integrals are checked by differentiating the result, so `+ C` is handled correctly). A plain equation being *solved* (`3a = 6`) is left for the surrounding derivation, not flagged as a false identity.
- **Editing a line re-reads the whole line.** A checkpoint re-transcribes the full content of any row you touched (not just the new strokes), and the backend replaces that row's transcription rather than appending a fragment — so modifying a correct line into a wrong one is caught, not just rewriting it from scratch. Erasing a line clears its verdict, and unchanged rows are cached (not re-transcribed), so cost stays ~one transcription per edit.
- **Stacked fraction lines are the hard segmentation case.** A fraction legitimately spans two rows, so separating several stacked fraction-bearing equations in *live* on-canvas segmentation is imperfect. It's mitigated at the transcription layer — the reader emits one claim per written line even when a block contains several — so verdicts stay correct even if the block boundaries are coarse.
- **Checker fixes are shared; reader fixes live in the prompt.** All CAS/state-machine logic (`arithmetic_check.py`, `derivation.py`) is used identically by the prototype loop and the live API server, so those fixes apply to both automatically. Transcription-quality improvements only reach the live version through `TRANSCRIBE_SYSTEM`.

## Status

Milestones M1–M7 are built: capture, triggering, segmentation/fusion, rendering, transcription interface, CAS checking, derivation state machine, non-blocking flags, and persistence with a feedback loop. The remaining work is real-world tuning driven by the measurement above — chiefly transcription fidelity on tiny marks and live segmentation of stacked fractions.
