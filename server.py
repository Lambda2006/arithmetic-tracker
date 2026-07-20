#!/usr/bin/env python3
"""
Arithmetic Tracker — M7 backend.

A small HTTP API that puts the real checker behind the prototype and persists
everything. It replaces the browser's mock verdict with a live call to the
M3–M5 pipeline, and stores checks + user corrections (the learning loop).

Storage is pluggable:
  * SupabaseStore  — used when SUPABASE_URL and SUPABASE_KEY are set.
  * SqliteStore    — local file fallback, so the whole thing runs and is
                     testable with no cloud credentials.

Endpoints:
  POST /api/session                      -> {session_id}
  POST /api/check    {session_id?, lines?|segments?, meta?}
                                          -> {session_id, results[], summary}
  POST /api/correction {session_id, check_id?, seg_index?, flagged_as, user_label, note?}
                                          -> {ok, id}
  GET  /api/session/<id>/report          -> {checks[], corrections[]}
  GET  /health

Transcription (segments -> text) needs ANTHROPIC_API_KEY; the `lines` form skips
it so the checker + persistence are testable offline.

Run:  pip install flask; python3 server.py     # http://127.0.0.1:8000
"""

from __future__ import annotations
import os
import hmac
import json
import uuid
import sqlite3
from datetime import datetime, timezone

from flask import Flask, request, jsonify

from derivation import DerivationChecker

NOW = lambda: datetime.now(timezone.utc).isoformat()

def _load_env(path=".env"):
    """Load KEY=VALUE lines from a local .env so the user only pastes a key."""
    if not os.path.exists(path):
        return
    for line in open(path):
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        v = v.strip().strip('"').strip("'")
        if v:
            os.environ.setdefault(k.strip(), v)


_load_env()


# --------------------------------------------------------------------------- #
#  storage
# --------------------------------------------------------------------------- #

class SqliteStore:
    """Local dev store — no cloud needed. Mirrors the Supabase schema."""

    def __init__(self, path=None):
        path = path or os.environ.get("DB_PATH", "arithmetic_tracker.db")
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.executescript("""
            create table if not exists sessions(id text primary key, started_at text, meta text);
            create table if not exists checks(id text primary key, session_id text, line_index int,
                line_text text, relation text, anchor_text text, verdict text,
                conditional int, detail text, confidence real, created_at text);
            create table if not exists corrections(id text primary key, session_id text, check_id text,
                seg_index int, flagged_as text, user_label text, note text, created_at text);
        """)
        self.db.commit()

    def create_session(self, meta):
        sid = str(uuid.uuid4())
        self.db.execute("insert into sessions values(?,?,?)",
                        (sid, NOW(), json.dumps(meta or {})))
        self.db.commit()
        return sid

    def save_check(self, session_id, i, rec):
        cid = str(uuid.uuid4())
        self.db.execute("insert into checks values(?,?,?,?,?,?,?,?,?,?,?)",
                        (cid, session_id, i, rec["line_text"], rec["relation"],
                         rec["anchor_text"], rec["verdict"], int(rec["conditional"]),
                         rec["detail"], rec.get("confidence"), NOW()))
        self.db.commit()
        return cid

    def save_correction(self, p):
        cid = str(uuid.uuid4())
        self.db.execute("insert into corrections values(?,?,?,?,?,?,?,?)",
                        (cid, p["session_id"], p.get("check_id"), p.get("seg_index"),
                         p.get("flagged_as"), p["user_label"], p.get("note"), NOW()))
        self.db.commit()
        return cid

    def report(self, session_id):
        cur = self.db.execute(
            "select line_index,line_text,relation,anchor_text,verdict,conditional,detail "
            "from checks where session_id=? order by line_index", (session_id,))
        checks = [dict(zip([c[0] for c in cur.description], r)) for r in cur.fetchall()]
        cur = self.db.execute(
            "select check_id,seg_index,flagged_as,user_label,note,created_at "
            "from corrections where session_id=? order by created_at", (session_id,))
        corr = [dict(zip([c[0] for c in cur.description], r)) for r in cur.fetchall()]
        return {"checks": checks, "corrections": corr}


class SupabaseStore:
    """Cloud store — used when SUPABASE_URL / SUPABASE_KEY are set."""

    def __init__(self, url, key):
        from supabase import create_client
        self.sb = create_client(url, key)

    def create_session(self, meta):
        r = self.sb.table("sessions").insert({"meta": meta or {}}).execute()
        return r.data[0]["id"]

    def save_check(self, session_id, i, rec):
        r = self.sb.table("checks").insert({
            "session_id": session_id, "line_index": i, "line_text": rec["line_text"],
            "relation": rec["relation"], "anchor_text": rec["anchor_text"],
            "verdict": rec["verdict"], "conditional": rec["conditional"],
            "detail": rec["detail"], "confidence": rec.get("confidence"),
        }).execute()
        return r.data[0]["id"]

    def save_correction(self, p):
        r = self.sb.table("corrections").insert({
            "session_id": p["session_id"], "check_id": p.get("check_id"),
            "seg_index": p.get("seg_index"), "flagged_as": p.get("flagged_as"),
            "user_label": p["user_label"], "note": p.get("note"),
        }).execute()
        return r.data[0]["id"]

    def report(self, session_id):
        checks = self.sb.table("checks").select("*").eq("session_id", session_id).order("line_index").execute().data
        corr = self.sb.table("corrections").select("*").eq("session_id", session_id).execute().data
        return {"checks": checks, "corrections": corr}


def make_store():
    url, key = os.environ.get("SUPABASE_URL"), os.environ.get("SUPABASE_KEY")
    if url and key:
        print("storage: Supabase")
        return SupabaseStore(url, key)
    print("storage: SQLite (local dev — set SUPABASE_URL/SUPABASE_KEY for cloud)")
    return SqliteStore()


# --------------------------------------------------------------------------- #
#  verdict -> wire status
# --------------------------------------------------------------------------- #

def verdict_status(v):
    if v is None:
        return "unchecked"
    if v.review:
        # uncertain — a low-confidence read OR an unparseable line. We can't judge
        # it, so surface amber "review", never a red "flag" we can't stand behind.
        return "review"
    if not v.ok:
        return "flag"
    if v.conditional:
        return "conditional"
    return "valid"


def transcribe_segments(segments):
    """segments (with strokes) -> typed lines. Needs ANTHROPIC_API_KEY."""
    from segment_to_image import render_segment, is_noise
    from arithmetic_check import transcribe_segment
    lines = []
    for i, seg in enumerate(segments):
        strokes = seg.get("strokes", [])
        if is_noise(strokes):
            continue
        img = render_segment(strokes, f"_seg_{i:03d}.png")[0]
        for ln in transcribe_segment(img).get("lines", []):
            ln["segment"] = i
            lines.append(ln)
    return lines


# --------------------------------------------------------------------------- #
#  app
# --------------------------------------------------------------------------- #

app = Flask(__name__, static_folder="static", static_url_path="")
store = make_store()

# Per-session accumulated transcript, so the derivation state machine keeps its
# anchor and bindings across checkpoints (each browser checkpoint is one request).
SESSION_LINES: dict = {}
# Per-session row state for the live path: rowKey -> {hash, lines}. Lets an edit
# to a line REPLACE that row (not append a fragment) and skip re-transcribing
# unchanged rows.
SESSION_ROWS: dict = {}


@app.after_request
def cors(resp):
    resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Access-Control-Allow-Headers"] = "Content-Type"
    resp.headers["Access-Control-Allow-Methods"] = "GET,POST,OPTIONS"
    return resp


# --------------------------------------------------------------------------- #
#  access gate (deployment) — a shared password protects the whole app so a
#  public URL can't burn the Anthropic key. No gate when APP_PASSWORD is unset
#  (local dev). Log in with any username + the password.
# --------------------------------------------------------------------------- #
APP_PASSWORD = os.environ.get("APP_PASSWORD")


@app.before_request
def _require_password():
    if not APP_PASSWORD:
        return                                  # local dev: no gate
    if request.method == "OPTIONS" or request.path == "/health":
        return
    auth = request.authorization
    if not auth or not hmac.compare_digest(auth.password or "", APP_PASSWORD):
        from flask import Response
        return Response("Password required", 401,
                        {"WWW-Authenticate": 'Basic realm="Arithmetic Tracker"'})


@app.route("/")
def index():
    from flask import send_from_directory
    return send_from_directory(app.static_folder, "index.html")


@app.route("/health")
def health():
    try:
        import anthropic  # noqa: F401
        has_anthropic = True
    except ImportError:
        has_anthropic = False
    return jsonify(ok=True, storage=type(store).__name__,
                   anthropic_installed=has_anthropic,
                   api_key_set=bool(os.environ.get("ANTHROPIC_API_KEY")),
                   model=os.environ.get("MODEL", "claude-opus-4-8"))


@app.route("/api/session", methods=["POST", "OPTIONS"])
def session():
    if request.method == "OPTIONS":
        return ("", 204)
    meta = (request.json or {}).get("meta", {})
    return jsonify(session_id=store.create_session(meta))


@app.route("/api/check", methods=["POST", "OPTIONS"])
def check():
    if request.method == "OPTIONS":
        return ("", 204)
    try:
        return _check()
    except Exception as e:                # never leak a bare 500 — say why
        import traceback
        traceback.print_exc()             # full trace in the server terminal
        return jsonify(error=f"{type(e).__name__}: {e}"), 500


def _result_rec(session_id, r):
    v = r.verdict
    rec = {
        "line_index": r.index, "line_text": r.text, "relation": r.relation,
        "anchor_text": r.anchor, "verdict": verdict_status(v),
        "conditional": bool(v and v.conditional),
        "detail": (v.detail if v else "not checked"),
        "rowKey": getattr(r, "_rowkey", None), "confidence": None,
    }
    rec["check_id"] = store.save_check(session_id, r.index, rec)
    return rec


def _summary(out):
    checked = [r for r in out if r["verdict"] != "unchecked"]
    return {"total": len(out), "checked": len(checked),
            "flagged": sum(r["verdict"] == "flag" for r in checked),
            "conditional": sum(r["conditional"] for r in out)}


def _check():
    data = request.json or {}
    session_id = data.get("session_id") or store.create_session(data.get("meta", {}))

    if "segments" in data:
        return _check_rows(session_id, data["segments"])

    # Offline / prototype path: pre-transcribed lines (append or replace).
    if "lines" not in data:
        return jsonify(error="provide 'lines' or 'segments'"), 400
    lines = data["lines"]
    append = data.get("append", False)
    n_new = len(lines)
    if append:
        run_lines = SESSION_LINES.setdefault(session_id, [])
        run_lines.extend(lines)
    else:
        run_lines = lines
    results = DerivationChecker().run(run_lines)
    subset = results[-n_new:] if (append and n_new) else results
    out = [_result_rec(session_id, r) for r in subset]
    return jsonify(session_id=session_id, results=out, summary=_summary(out))


def _check_rows(session_id, segments):
    """Row-keyed live path. Each segment carries the FULL strokes of a row plus a
    content `hash`, so EDITING a line re-reads the whole line (not just the new
    strokes) and REPLACES that row's transcription instead of appending a fragment.
    Unchanged rows (same hash) reuse their cached transcription — so cost stays ~1
    transcription per edit, not one per line on the page."""
    if not os.environ.get("ANTHROPIC_API_KEY"):
        return jsonify(error="transcription needs ANTHROPIC_API_KEY; "
                             "send pre-transcribed 'lines' instead"), 400
    from segment_to_image import render_segment, is_noise
    from arithmetic_check import transcribe_segment

    rows = SESSION_ROWS.setdefault(session_id, {})
    sent = set()
    for seg in segments:
        rk = seg.get("rowKey", (seg.get("rows") or [0])[0])
        sent.add(rk)
        h, strokes = seg.get("hash"), seg.get("strokes", [])
        cached = rows.get(rk)
        if cached and h is not None and cached.get("hash") == h:
            continue                                   # unchanged row: reuse
        if not strokes or is_noise(strokes):           # erased/empty row -> drop it
            rows[rk] = {"hash": h, "lines": []}
            continue
        img = render_segment(strokes, f"_seg_{rk}.png")[0]
        rows[rk] = {"hash": h, "lines": transcribe_segment(img).get("lines", [])}

    # Build the page in row order and check the whole thing.
    ordered = []
    for rk in sorted(rows):
        for ln in rows[rk]["lines"]:
            ordered.append((rk, ln))
    results = DerivationChecker().run([ln for _, ln in ordered])
    for (rk, _), r in zip(ordered, results):
        r._rowkey = rk                                 # tag for the response

    out = [_result_rec(session_id, r) for r, (rk, _) in zip(results, ordered) if rk in sent]
    return jsonify(session_id=session_id, results=out, summary=_summary(out))


@app.route("/api/correction", methods=["POST", "OPTIONS"])
def correction():
    if request.method == "OPTIONS":
        return ("", 204)
    p = request.json or {}
    if not p.get("session_id") or not p.get("user_label"):
        return jsonify(error="session_id and user_label required"), 400
    return jsonify(ok=True, id=store.save_correction(p))


@app.route("/api/session/<sid>/report")
def report(sid):
    return jsonify(store.report(sid))


# Prototyping: save the strokes behind a false alarm. Local dev writes into
# "<app>/false alarms/"; override with FALSE_ALARM_DIR. Non-fatal if the disk
# is read-only or ephemeral (e.g. a hosted deploy) — never 500s the client.
FALSE_ALARM_DIR = os.environ.get(
    "FALSE_ALARM_DIR", os.path.join(os.path.dirname(os.path.abspath(__file__)), "false alarms"))


@app.route("/api/false_alarm", methods=["POST", "OPTIONS"])
def false_alarm():
    if request.method == "OPTIONS":
        return ("", 204)
    data = request.get_json(silent=True) or {}
    try:
        os.makedirs(FALSE_ALARM_DIR, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H-%M-%S")
        fn = f"false-alarm_{stamp}.json"
        path = os.path.join(FALSE_ALARM_DIR, fn)
        i = 1
        while os.path.exists(path):          # avoid clobbering same-second saves
            fn = f"false-alarm_{stamp}_{i}.json"
            path = os.path.join(FALSE_ALARM_DIR, fn)
            i += 1
        with open(path, "w") as fh:
            json.dump(data, fh, indent=2)
        return jsonify(ok=True, file=fn)
    except Exception as e:               # read-only/ephemeral disk: don't break the UI
        return jsonify(ok=False, error=str(e))


if __name__ == "__main__":
    # Local dev entry point. In production a container host runs this via gunicorn
    # (see render.yaml); gunicorn binds 0.0.0.0:$PORT itself.
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 8000)))
