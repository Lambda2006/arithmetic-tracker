-- Arithmetic Tracker — M7 persistence schema (Postgres / Supabase)
-- Run in the Supabase SQL editor, or `supabase db push` with a migration.
--
-- Four tables:
--   sessions     — one writing session (a page / study block)
--   segments     — captured fused ink segments (one expression each)
--   checks       — the verdict produced for each checked line
--   corrections  — user feedback (false alarm / confirmed), the M4/M6 tuning loop
--
-- Everything is scoped to auth.uid() via RLS so a user only sees their own data.

-- ---------------------------------------------------------------------------
create table if not exists public.sessions (
    id          uuid primary key default gen_random_uuid(),
    user_id     uuid not null default auth.uid() references auth.users(id) on delete cascade,
    started_at  timestamptz not null default now(),
    meta        jsonb not null default '{}'::jsonb   -- rowHeight, idleMs, device, ...
);

-- ---------------------------------------------------------------------------
create table if not exists public.segments (
    id          uuid primary key default gen_random_uuid(),
    session_id  uuid not null references public.sessions(id) on delete cascade,
    seg_index   int  not null,
    rows        int[] not null default '{}',
    fused       boolean not null default false,
    strokes     jsonb not null,                      -- raw ink: [{points:[{x,y,p,t}]}]
    created_at  timestamptz not null default now()
);
create index if not exists segments_session_idx on public.segments(session_id);

-- ---------------------------------------------------------------------------
create table if not exists public.checks (
    id           uuid primary key default gen_random_uuid(),
    session_id   uuid not null references public.sessions(id) on delete cascade,
    segment_id   uuid references public.segments(id) on delete set null,
    line_index   int  not null,
    line_text    text,                               -- transcribed text
    relation     text,                               -- continue|fresh|define|substitute|annotation
    anchor_text  text,                               -- what it was compared against
    verdict      text not null,                      -- valid|flag|review|conditional|unchecked
    conditional  boolean not null default false,
    detail       text,
    confidence   real,
    created_at   timestamptz not null default now()
);
create index if not exists checks_session_idx on public.checks(session_id);

-- ---------------------------------------------------------------------------
-- The learning loop: when a user dismisses a flag as a false alarm (or confirms
-- a real one), it lands here. This is the labeled dataset for measuring the
-- true/false-positive ratio and tuning the checker + transcription over time.
create table if not exists public.corrections (
    id           uuid primary key default gen_random_uuid(),
    session_id   uuid not null references public.sessions(id) on delete cascade,
    check_id     uuid references public.checks(id) on delete set null,
    seg_index    int,
    flagged_as   text,                               -- verdict that was shown
    user_label   text not null,                      -- 'false_alarm' | 'confirmed'
    note         text,
    created_at   timestamptz not null default now()
);
create index if not exists corrections_session_idx on public.corrections(session_id);

-- ---------------------------------------------------------------------------
-- Row-level security: each user sees only their own rows.
alter table public.sessions    enable row level security;
alter table public.segments    enable row level security;
alter table public.checks      enable row level security;
alter table public.corrections enable row level security;

create policy "own sessions"    on public.sessions
    for all using (user_id = auth.uid()) with check (user_id = auth.uid());

-- child tables inherit ownership through their session
create policy "own segments"    on public.segments
    for all using (exists (select 1 from public.sessions s where s.id = session_id and s.user_id = auth.uid()))
    with check (exists (select 1 from public.sessions s where s.id = session_id and s.user_id = auth.uid()));

create policy "own checks"      on public.checks
    for all using (exists (select 1 from public.sessions s where s.id = session_id and s.user_id = auth.uid()))
    with check (exists (select 1 from public.sessions s where s.id = session_id and s.user_id = auth.uid()));

create policy "own corrections" on public.corrections
    for all using (exists (select 1 from public.sessions s where s.id = session_id and s.user_id = auth.uid()))
    with check (exists (select 1 from public.sessions s where s.id = session_id and s.user_id = auth.uid()));

-- Handy view: false-alarm rate per session (product health metric).
create or replace view public.session_quality as
select
    s.id  as session_id,
    count(c.*)                                            as checks_total,
    count(c.*) filter (where c.verdict = 'flag')          as flags,
    count(co.*) filter (where co.user_label = 'false_alarm') as false_alarms,
    count(co.*) filter (where co.user_label = 'confirmed')   as confirmed
from public.sessions s
left join public.checks c       on c.session_id = s.id
left join public.corrections co on co.session_id = s.id
group by s.id;
