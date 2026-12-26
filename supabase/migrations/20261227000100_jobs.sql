-- Phase 2: Jobs and Archive in Postgres with the Sheet's exact layout (jobbot/store/jobs_schema.py).
-- Replaces the typed phase-1 drafts of public.postings and public.user_jobs (never used: refuses to run if either has
-- rows). Every Sheet column is a text column with the same name, so every cell keeps its exact string; typed views
-- for the web app come in phase 3. Rows are never deleted: the Archive tab is user_jobs.archived_at is not null.

do $$
begin
  if exists (select 1 from public.user_jobs) or exists (select 1 from public.postings) then
    raise exception 'postings/user_jobs already hold rows; this migration only replaces the empty phase-1 drafts';
  end if;
end $$;

alter table public.job_events drop constraint if exists job_events_posting_id_fkey;
alter table public.outreach drop constraint if exists outreach_posting_id_fkey;
drop table public.user_jobs;
drop table public.postings;
drop function if exists jobbot_private.bump_version();
drop type if exists public.job_status;
drop type if exists public.manual_reason;

-- ── updated_at / version maintenance (server clock: the sync cache reads rows changed after a high-water mark) ──
create function jobbot_private.touch_row() returns trigger
  language plpgsql set search_path = ''
as $$
begin
  new.updated_at := clock_timestamp();
  if tg_op = 'UPDATE' and tg_table_name = 'user_jobs' then
    new.version := old.version + 1;
  end if;
  return new;
end $$;
revoke all on function jobbot_private.touch_row() from public, anon;

-- ── shared posting: the scraper's columns ───────────────────────────────────────────────────────────────────────
create table public.postings (
  id bigint generated always as identity primary key,
  job_key text not null unique,
  scraped_at text not null default '', posted_at text not null default '', company text not null default '',
  title text not null default '', location text not null default '', region text not null default '',
  url text not null default '', ats text not null default '', source text not null default '',
  match_type text not null default '', is_priority text not null default '', yc_batch text not null default '',
  salary_min text not null default '', salary_max text not null default '', salary_currency text not null default '',
  salary_interval text not null default '', salary_source text not null default '', flags text not null default '',
  apply_channel text not null default '', description text not null default '', source_url text not null default '',
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default clock_timestamp()
);
create index postings_updated on public.postings (updated_at);
create trigger postings_touch before insert or update on public.postings
  for each row execute function jobbot_private.touch_row();

-- ── the user's row for a posting: the rating/apply columns ──────────────────────────────────────────────────────
create table public.user_jobs (
  user_id uuid not null default jobbot_private.current_user_id() references auth.users (id) on delete cascade,
  posting_id bigint not null references public.postings (id) on delete cascade,
  seq bigint generated always as identity,          -- row order in the tab (insertion order, like Sheet appends)
  archived_at timestamptz,                          -- set: the row is in the Archive tab
  status text not null default '', fit_score text not null default '', pay_score text not null default '',
  priority text not null default '', fit_notes text not null default '', must_haves text not null default '',
  nice_to_haves text not null default '', missing_reqs text not null default '',
  tailor_decision text not null default '', coverage text not null default '', resume_file text not null default '',
  cover_letter_file text not null default '', guard text not null default '', contact_plan text not null default '',
  applied_at text not null default '', apply_notes text not null default '',
  needs_human_reason text not null default '', confirmation text not null default '',
  record_file text not null default '', outcome text not null default '', outcome_date text not null default '',
  my_notes text not null default '', rated_at text not null default '', hot text not null default '',
  hot_notified text not null default '',
  version integer not null default 1,
  updated_at timestamptz not null default clock_timestamp(),
  primary key (user_id, posting_id),
  unique (seq)
);
create index user_jobs_tab_order on public.user_jobs (user_id, (archived_at is not null), archived_at, seq);
create index user_jobs_status on public.user_jobs (user_id, status);
create index user_jobs_updated on public.user_jobs (user_id, updated_at);
create trigger user_jobs_touch before insert or update on public.user_jobs
  for each row execute function jobbot_private.touch_row();

alter table public.job_events add constraint job_events_posting_id_fkey
  foreign key (posting_id) references public.postings (id);
alter table public.outreach add constraint outreach_posting_id_fkey
  foreign key (posting_id) references public.postings (id) on delete set null;

-- ── grants (no delete anywhere: rows are never deleted) ─────────────────────────────────────────────────────────
revoke all on public.postings, public.user_jobs from anon, authenticated, jobbot_agent, jobbot_scraper;
revoke all on sequence public.postings_id_seq, public.user_jobs_seq_seq
  from anon, authenticated, jobbot_agent, jobbot_scraper;
grant select on public.postings to authenticated;
grant select, insert, update on public.user_jobs to authenticated;
grant select, insert, update on public.postings, public.user_jobs to jobbot_agent, jobbot_scraper;
grant usage on sequence public.postings_id_seq, public.user_jobs_seq_seq to jobbot_agent, jobbot_scraper;
grant select, insert on public.runs to jobbot_scraper;   -- scraper runs (Runs) move with the Jobs cutover
grant usage on sequence public.runs_id_seq to jobbot_scraper;

-- ── row level security ──────────────────────────────────────────────────────────────────────────────────────────
alter table public.postings enable row level security;
alter table public.user_jobs enable row level security;

create policy aal2_only on public.postings as restrictive for all to authenticated
  using ((select auth.jwt() ->> 'aal') = 'aal2');
create policy aal2_only on public.user_jobs as restrictive for all to authenticated
  using ((select auth.jwt() ->> 'aal') = 'aal2');

-- postings are shared: every signed-in user and both service roles read them; the two service roles write them
create policy read_all on public.postings for select to authenticated, jobbot_agent, jobbot_scraper using (true);
create policy service_insert on public.postings for insert to jobbot_agent, jobbot_scraper with check (true);
create policy service_update on public.postings for update to jobbot_agent, jobbot_scraper
  using (true) with check (true);

-- user_jobs: only the owner's rows, for the signed-in owner and for each role's linked owner (agent_owners)
create policy owner_rw on public.user_jobs for all to authenticated
  using (user_id = (select auth.uid())) with check (user_id = (select auth.uid()));
create policy service_rw on public.user_jobs for all to jobbot_agent, jobbot_scraper
  using (user_id = (select jobbot_private.current_user_id()))
  with check (user_id = (select jobbot_private.current_user_id()));

-- the scraper records its runs for its owner (it cannot read or change anyone's questions, accounts or events)
create policy scraper_runs on public.runs for all to jobbot_scraper
  using (user_id = (select jobbot_private.current_user_id()))
  with check (user_id = (select jobbot_private.current_user_id()));

insert into jobbot_private.schema_migrations (version) values ('20261227000100_jobs') on conflict do nothing;
