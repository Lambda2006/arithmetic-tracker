# Deploying to Render

The app runs as one long-lived Flask process (that's why a container host, not
Vercel). These steps put it online behind a password.

## 1. Put the code on GitHub

From the `Arithmetic Tracker` folder:

```bash
git init
git add .
git commit -m "Arithmetic Tracker"
```

Then create an **empty** repo on GitHub and push to it:

```bash
git remote add origin https://github.com/<you>/arithmetic-tracker.git
git branch -M main
git push -u origin main
```

`.env` is git-ignored, so your API key never leaves your machine — you'll set it
on Render as a secret instead.

## 2. Create the service on Render

1. Go to <https://dashboard.render.com> and sign in (free tier is fine).
2. **New +  →  Blueprint**, and select your `arithmetic-tracker` repo. Render
   reads `render.yaml` and configures the web service automatically.
   *(If you'd rather not use the blueprint: New + → Web Service → pick the repo →
   Runtime `Python 3`, Build `pip install -r requirements.txt`, Start
   `gunicorn --workers 1 --threads 8 --timeout 120 --bind 0.0.0.0:$PORT server:app`,
   Health check path `/health`.)*
3. When prompted for environment variables, set the two secrets:
   - `ANTHROPIC_API_KEY` — your Anthropic key
   - `APP_PASSWORD` — a password you choose (anyone using the app types this)
4. **Create / Deploy.** First build takes a few minutes (installing SymPy etc.).

## 3. Use it

Open the URL Render gives you (`https://arithmetic-tracker.onrender.com`). The
browser asks for a login: **any username + your `APP_PASSWORD`**. Then write.

## Notes

- **Password gate.** Every route except `/health` requires the password. Without
  `APP_PASSWORD` set (i.e. locally) there's no gate. To rotate it, change the env
  var in Render and redeploy.
- **Free tier sleeps.** After ~15 min idle the service spins down; the next
  request wakes it (~30 s cold start). Fine for personal use; upgrade the plan to
  keep it always-on.
- **Persistence.** History/feedback are stored in an ephemeral SQLite file
  (`/tmp`) that resets on each deploy/restart — the live checker is fully
  functional, but saved history isn't durable yet. For durable storage, add a
  Supabase project, run `schema.sql`, set `SUPABASE_URL` / `SUPABASE_KEY`, and
  `pip install supabase` (uncomment it in `requirements.txt`).
- **One worker on purpose.** The live-editing model keeps per-session row state
  in memory, so the service runs a single gunicorn worker (with threads for
  concurrency). If you ever need to scale to multiple workers/instances, move
  that state to Supabase first.
- **Cost.** Each check calls the Anthropic API on your key. The password gate is
  what stops a stray visitor from spending it — keep it private.
