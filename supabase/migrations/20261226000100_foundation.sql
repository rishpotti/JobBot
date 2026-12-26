-- Foundation: private schema, roles, every table of plan section 3.1, deny-by-default RLS, answer_question().
-- Plain SQL: runs on Supabase and on plain Postgres 16 + supabase/tests/shim.sql. Its schema-wide revokes also cover `pending_jobs`, which the scraper reaches with the service key, so nothing changes for it.
-- Phase-2 leftover: postings.search_vector (generated tsvector) and its gin index are added with the Jobs cutover.

-- ── private schema, roles ───────────────────────────────────────────────────────────────────────────────────────
create schema if not exists jobbot_private;
revoke all on schema jobbot_private from public, anon;

do $$
begin
  if not exists (select from pg_roles where rolname = 'jobbot_agent') then
    create role jobbot_agent nologin noinherit;
  end if;
  if not exists (select from pg_roles where rolname = 'jobbot_scraper') then
    create role jobbot_scraper nologin noinherit;
  end if;
end $$;

grant usage on schema public to jobbot_agent, jobbot_scraper;
grant usage on schema jobbot_private to authenticated, jobbot_agent, jobbot_scraper;

create table if not exists jobbot_private.schema_migrations (
  version text primary key,
  applied_at timestamptz not null default now(),
  checksum text                                   -- sha256 of the file, filled in by scripts.db migrate
);
alter table jobbot_private.schema_migrations enable row level security;
revoke all on jobbot_private.schema_migrations from public, anon, authenticated, jobbot_scraper;
grant select on jobbot_private.schema_migrations to jobbot_agent;  -- `scripts.db status`
create policy agent_read on jobbot_private.schema_migrations for select to jobbot_agent using (true);

create table jobbot_private.agent_owners (
  role_name text primary key,
  user_id uuid not null references auth.users (id) on delete cascade
);
alter table jobbot_private.agent_owners enable row level security;      -- no policies: only the definer function reads it
revoke all on jobbot_private.agent_owners from public, anon, authenticated, jobbot_agent, jobbot_scraper;

-- The signed-in user's id, or (for the agent's direct Postgres connection) the owner linked to the login role.
create function jobbot_private.current_user_id() returns uuid
  language sql stable security definer set search_path = ''
as $$
  -- jobbot logins may set request.jwt.* themselves, so for them only the owner link counts, never auth.uid()
  select case when session_user in ('jobbot_agent', 'jobbot_scraper')
              then (select o.user_id from jobbot_private.agent_owners o where o.role_name = session_user)
              else auth.uid() end
$$;
revoke all on function jobbot_private.current_user_id() from public, anon;
grant execute on function jobbot_private.current_user_id() to authenticated, jobbot_agent, jobbot_scraper;

create function jobbot_private.bump_version() returns trigger
  language plpgsql set search_path = ''
as $$
begin
  new.version := old.version + 1;
  new.updated_at := now();
  return new;
end $$;
revoke all on function jobbot_private.bump_version() from public, anon;

-- ── enums ───────────────────────────────────────────────────────────────────────────────────────────────────────
create type public.job_status as enum
  ('new', 'rated', 'ready', 'applying', 'applied', 'needs_human', 'manual', 'skip', 'expired');
create type public.manual_reason as enum ('user', 'daily_pick', 'referral', 'company_rule');

-- ── shared: postings (written by the scraper) ───────────────────────────────────────────────────────────────────
create table public.postings (
  id bigint generated always as identity primary key,
  job_key text not null unique,
  company text not null default '', title text not null default '', location text not null default '',
  region text not null default '', url text not null default '', source_url text not null default '',
  ats text not null default '', source text not null default '', apply_channel text not null default '',
  posted_at timestamptz, scraped_at timestamptz not null default now(),
  salary_min numeric, salary_max numeric, salary_currency text, salary_interval text, salary_source text,
  flags text[] not null default '{}', description text not null default '', description_fetched_at timestamptz,
  is_priority boolean not null default false, yc_batch text not null default ''
);

-- ── private, one row per (user, posting) ────────────────────────────────────────────────────────────────────────
create table public.user_jobs (
  user_id uuid not null default jobbot_private.current_user_id() references auth.users (id) on delete cascade,
  posting_id bigint not null references public.postings (id) on delete cascade,
  status public.job_status not null default 'new',
  fit_score numeric, pay_score numeric, priority numeric, hot boolean not null default false,
  hot_notified_at timestamptz,
  fit_notes text not null default '', must_haves text not null default '', nice_to_haves text not null default '',
  missing_reqs text not null default '',
  variant text not null default '', tailor_decision text not null default '', coverage text not null default '',
  resume_path text not null default '', cover_letter_path text not null default '',
  manual_reason public.manual_reason, pinned_ready boolean not null default false,
  claimed_by text, claimed_at timestamptz,
  needs_human_reason text not null default '', applied_at timestamptz, confirmation text not null default '',
  record_path text not null default '', outcome text not null default '', outcome_date date,
  my_notes text not null default '', rated_at timestamptz,
  version integer not null default 1,
  updated_at timestamptz not null default now(),
  primary key (user_id, posting_id)
);
create trigger user_jobs_bump before update on public.user_jobs
  for each row execute function jobbot_private.bump_version();
create index user_jobs_status_priority on public.user_jobs (user_id, status, priority desc);
create index user_jobs_hot on public.user_jobs (user_id, hot) where hot;

create table public.job_events (                       -- append-only: no update/delete for any app role
  id bigint generated always as identity primary key,
  user_id uuid not null default jobbot_private.current_user_id() references auth.users (id) on delete cascade,
  posting_id bigint references public.postings (id),  -- filled from phase 2
  job_key text, action text not null, actor text not null default 'dashboard',
  before jsonb, after jsonb, detail jsonb not null default '{}'::jsonb,
  at timestamptz not null default now()
);
create index job_events_user_posting on public.job_events (user_id, posting_id, at desc);
create unique index job_events_import_key on public.job_events (user_id, at, action, (coalesce(job_key, '')));

create table public.questions (
  id bigint generated always as identity primary key,
  user_id uuid not null default jobbot_private.current_user_id() references auth.users (id) on delete cascade,
  job_key text not null, company text not null default '', question text not null,
  field_type text not null default '', options text not null default '', answer text not null default '',
  asked_at timestamptz not null default now(), answered_at timestamptz,
  copied_to_bank boolean not null default false,
  unique (user_id, job_key, question)                  -- question stored stripped
);

create table public.answer_bank (
  id bigint generated always as identity primary key,
  user_id uuid not null default jobbot_private.current_user_id() references auth.users (id) on delete cascade,
  question_norm text not null, question text not null, answer text not null default '',
  source text not null default '', updated_at timestamptz not null default now(),
  unique (user_id, question_norm)
);

create table public.outreach (
  id bigint generated always as identity primary key,
  user_id uuid not null default jobbot_private.current_user_id() references auth.users (id) on delete cascade,
  posting_id bigint references public.postings (id) on delete set null,
  company text not null default '', name text not null default '', role text not null default '',
  profile_url text not null default '', tie text not null default '', channel text not null default '',
  email text not null default '', status text not null default '', gmail_draft_id text not null default '',
  notes text not null default '', created_at timestamptz not null default now(), updated_at timestamptz
);

create table public.runs (
  id bigint generated always as identity primary key,
  user_id uuid not null default jobbot_private.current_user_id() references auth.users (id) on delete cascade,
  run_at timestamptz not null default now(), mode text not null, slot text not null default '',
  status text not null check (status in ('ok', 'error')), note text not null default '',
  sources text not null default '', filters text not null default '', rows_written integer not null default 0,
  errors text not null default '', duration_s integer not null default 0, cost_usd numeric, turns integer,
  unique (user_id, run_at, mode, slot)
);

create table public.ats_accounts (
  user_id uuid not null default jobbot_private.current_user_id() references auth.users (id) on delete cascade,
  site text not null check (site = lower(site)), created_at timestamptz not null default now(),
  primary key (user_id, site)
);

create table public.commands (
  id bigint generated always as identity primary key,
  user_id uuid not null default jobbot_private.current_user_id() references auth.users (id) on delete cascade,
  kind text not null, payload jsonb not null default '{}'::jsonb, status text not null default 'queued',
  created_at timestamptz not null default now(), picked_at timestamptz, finished_at timestamptz, result jsonb
);

create table public.agents (
  user_id uuid not null default jobbot_private.current_user_id() references auth.users (id) on delete cascade,
  agent_id text not null, last_seen_at timestamptz not null default now(), version text not null default '',
  primary key (user_id, agent_id)
);

create table public.user_settings (
  user_id uuid primary key default jobbot_private.current_user_id() references auth.users (id) on delete cascade,
  targets jsonb not null default '{}'::jsonb, search jsonb not null default '{}'::jsonb
);

-- ── grants: nothing for anon; DML only where needed ─────────────────────────────────────────────────────────────
revoke all on all tables in schema public from anon;
revoke all on all sequences in schema public from anon, authenticated, jobbot_agent, jobbot_scraper;
revoke all on all tables in schema public from authenticated, jobbot_agent, jobbot_scraper;

grant select, insert, update, delete on
  public.user_jobs, public.questions, public.answer_bank, public.outreach, public.runs, public.ats_accounts,
  public.commands, public.agents, public.user_settings
  to authenticated, jobbot_agent;
grant select, insert on public.job_events to authenticated, jobbot_agent;
grant select on public.postings to authenticated, jobbot_agent;
grant select, insert, update on public.postings to jobbot_scraper;
grant usage on sequence
  public.questions_id_seq, public.answer_bank_id_seq, public.outreach_id_seq, public.runs_id_seq,
  public.commands_id_seq, public.job_events_id_seq
  to authenticated, jobbot_agent;
grant usage on sequence public.postings_id_seq to jobbot_scraper;

-- ── row level security: deny by default ─────────────────────────────────────────────────────────────────────────
do $$
declare
  t text;
  owned text[] := array['user_jobs', 'job_events', 'questions', 'answer_bank', 'outreach', 'runs', 'ats_accounts',
                        'commands', 'agents', 'user_settings'];
begin
  foreach t in array owned || array['postings'] loop
    execute format('alter table public.%I enable row level security', t);
    -- a stolen password (aal1) reads nothing: every authenticated policy is also gated on MFA
    execute format($f$create policy aal2_only on public.%I as restrictive for all to authenticated
                      using ((select auth.jwt() ->> 'aal') = 'aal2')$f$, t);
  end loop;
  foreach t in array owned loop
    if t = 'job_events' then
      execute $f$create policy owner_select on public.job_events for select to authenticated
                 using (user_id = (select auth.uid()))$f$;
      execute $f$create policy owner_insert on public.job_events for insert to authenticated
                 with check (user_id = (select auth.uid()))$f$;
      execute $f$create policy agent_select on public.job_events for select to jobbot_agent
                 using (user_id = (select jobbot_private.current_user_id()))$f$;
      execute $f$create policy agent_insert on public.job_events for insert to jobbot_agent
                 with check (user_id = (select jobbot_private.current_user_id()))$f$;
    else
      execute format($f$create policy owner_all on public.%I for all to authenticated
                        using (user_id = (select auth.uid())) with check (user_id = (select auth.uid()))$f$, t);
      execute format($f$create policy agent_all on public.%I for all to jobbot_agent
                        using (user_id = (select jobbot_private.current_user_id()))
                        with check (user_id = (select jobbot_private.current_user_id()))$f$, t);
    end if;
  end loop;
end $$;

create policy read_all on public.postings for select to authenticated, jobbot_agent using (true);
create policy scraper_select on public.postings for select to jobbot_scraper using (true);
create policy scraper_insert on public.postings for insert to jobbot_scraper with check (true);
create policy scraper_update on public.postings for update to jobbot_scraper using (true) with check (true);

-- ── answer_question: the one place the answer rules live (security invoker: RLS applies) ────────────────────────
create function public.answer_question(p_id bigint, p_answer text) returns public.questions
  language plpgsql security invoker set search_path = ''
as $$
declare
  v_answer text := btrim(coalesce(p_answer, ''));
  r public.questions;
begin
  if v_answer = '' then
    raise exception 'answer is empty' using errcode = '22023';
  end if;
  if length(v_answer) > 2000 then
    raise exception 'answer is longer than 2000 characters' using errcode = '22023';
  end if;
  select * into r from public.questions where id = p_id for update;
  if not found then
    raise exception 'question % not found', p_id using errcode = 'P0002';
  end if;
  if r.answer <> '' then
    raise exception 'question % is already answered', p_id using errcode = '55000';
  end if;
  update public.questions set answer = v_answer, answered_at = now() where id = p_id returning * into r;
  insert into public.job_events (job_key, action, actor, detail, at)
  values (r.job_key, 'answer', case when current_user = 'authenticated' then 'web' else 'agent' end,
          jsonb_build_object('action', 'answer', 'job_key', r.job_key, 'question_id', r.id), clock_timestamp());
  return r;
end $$;
revoke all on function public.answer_question(bigint, text) from public, anon, authenticated, service_role;
grant execute on function public.answer_question(bigint, text) to authenticated, jobbot_agent;

insert into jobbot_private.schema_migrations (version) values ('20261226000100_foundation') on conflict do nothing;
