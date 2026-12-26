-- Phase 3a: what the web app talks to. A typed read view over the text-column Jobs tables (jobs_board), the five job
-- transitions as SQL functions that mirror jobbot/jobqueue.py exactly (tests/test_web_sql.py proves the parity), and
-- Realtime for the three tables the app watches. Everything runs as the caller (security invoker): RLS and the aal2
-- policy apply, so a function only ever touches the caller's own active rows.

-- ── small helpers (private schema; invoker, so they hold no privileges of their own) ──────────────────────────────
-- Python's q.num(): "1,234" and "$5" are numbers, anything else unreadable is null.
create function jobbot_private.to_num(p text) returns numeric
  language sql immutable set search_path = ''
as $$
  select case when c ~ '^[+-]?([0-9]+\.?[0-9]*|\.[0-9]+)$' then c::numeric end
  from (select btrim(replace(replace(coalesce(p, ''), ',', ''), '$', ''), E' \t\r\n\f\v') as c) s
$$;

-- An ISO timestamp (or a date) as timestamptz, null when the text is not one.
create function jobbot_private.to_ts(p text) returns timestamptz
  language plpgsql stable set search_path = ''
as $$
declare c text := btrim(coalesce(p, ''), E' \t\r\n\f\v');
begin
  if c ~ '^\d{4}-\d\d-\d\d$' then c := c || 'T00:00:00Z'; end if;
  if c !~ '^\d{4}-\d\d-\d\d[T ]\d\d:\d\d(:\d\d(\.\d+)?)?(Z|[+-]\d\d(:?\d\d)?)?$' then return null; end if;
  return c::timestamptz;
exception when others then
  return null;
end $$;

-- jobqueue._segments / _drop / _join: notes are segments joined by " | ".
create function jobbot_private.note_segments(p text) returns text[]
  language sql immutable set search_path = ''
as $$
  select coalesce(array_agg(s order by o), '{}')
  from (select btrim(x, E' \t\r\n\f\v') as s, o
        from unnest(string_to_array(coalesce(p, ''), ' | ')) with ordinality as t(x, o)) q
  where s <> ''
$$;

create function jobbot_private.note_drop(p text, prefixes text[]) returns text[]
  language sql immutable set search_path = ''
as $$
  select coalesce(array_agg(s order by o), '{}')
  from unnest(jobbot_private.note_segments(p)) with ordinality as t(s, o)
  where not exists (select 1 from unnest(prefixes) pre where left(s, length(pre)) = pre)
$$;

create function jobbot_private.note_join(p text[]) returns text
  language sql immutable set search_path = ''
as $$
  select coalesce(string_agg(x, ' | ' order by o), '')
  from unnest(p) with ordinality as t(x, o) where x <> ''
$$;

-- Zone for "manual-apply:<date>": targets.timezone when set, else search.yaml's local_tz default; UTC if unknown.
create function jobbot_private.local_today(p_at timestamptz) returns text
  language plpgsql stable set search_path = ''
as $$
declare
  tz text := coalesce(nullif((select s.targets ->> 'timezone' from public.user_settings s limit 1), ''),
                      'America/New_York');
begin
  begin
    return to_char(p_at at time zone tz, 'YYYY-MM-DD');
  exception when others then
    return to_char(p_at at time zone 'UTC', 'YYYY-MM-DD');
  end;
end $$;

-- jobqueue.UNDO_COLUMNS as jsonb (jobqueue._prior).
create function jobbot_private.undo_cols(r public.user_jobs) returns jsonb
  language sql immutable set search_path = ''
as $$
  select jsonb_build_object('status', coalesce(r.status, ''), 'fit_notes', coalesce(r.fit_notes, ''),
                            'apply_notes', coalesce(r.apply_notes, ''), 'applied_at', coalesce(r.applied_at, ''),
                            'needs_human_reason', coalesce(r.needs_human_reason, ''))
$$;

create function jobbot_private.iso_utc(p_at timestamptz) returns text
  language sql immutable set search_path = ''
as $$ select to_char(p_at at time zone 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"Z"') $$;

-- The caller's active (not archived) row for a job_key, locked. RLS limits it to the caller's own rows.
create function jobbot_private.find_job(p_key text) returns public.user_jobs
  language plpgsql set search_path = ''
as $$
declare r public.user_jobs;
begin
  select u.* into r
  from public.user_jobs u join public.postings p on p.id = u.posting_id
  where p.job_key = p_key and u.archived_at is null
  for update of u;
  if not found then
    raise exception 'job_key % not found', p_key using errcode = 'P0002';
  end if;
  return r;
end $$;

-- One job_events row in the shape the dashboard's event store writes (PgEvents.append).
create function jobbot_private.log_job_event(p_before public.user_jobs, p_after public.user_jobs, p_action text,
                                             p_at timestamptz, p_extra jsonb default '{}'::jsonb) returns void
  language plpgsql set search_path = ''
as $$
declare k text;
begin
  select job_key into k from public.postings where id = p_after.posting_id;
  insert into public.job_events (posting_id, job_key, action, actor, before, after, detail, at)
  values (p_after.posting_id, k, p_action, case when current_user = 'authenticated' then 'web' else 'agent' end,
          jobbot_private.undo_cols(p_before), jobbot_private.undo_cols(p_after),
          jsonb_build_object('time', jobbot_private.iso_utc(p_at), 'action', p_action, 'job_key', k,
                             'prior', jobbot_private.undo_cols(p_before), 'after_status', p_after.status) || p_extra,
          clock_timestamp());
end $$;

-- ── the five transitions ────────────────────────────────────────────────────────────────────────────────────────
-- jobqueue.mark_manual_applied
create function public.mark_applied(p_job_key text) returns text
  language plpgsql security invoker set search_path = ''
as $$
declare
  r public.user_jobs := jobbot_private.find_job(p_job_key);
  n public.user_jobs;
  v_now timestamptz := clock_timestamp();
begin
  if lower(btrim(r.status, E' \t\r\n\f\v')) <> all (array['ready', 'manual', 'rated', 'new', 'needs_human']) then
    raise exception 'row is %; only ready, manual, rated, new, needs_human rows can be marked', quote_literal(r.status)
      using errcode = '55000';
  end if;
  update public.user_jobs set status = 'applied', applied_at = jobbot_private.iso_utc(v_now),
    apply_notes = jobbot_private.note_join(jobbot_private.note_drop(r.apply_notes, array['claimed:', 'manual-apply:'])
                    || ('manual-apply:' || jobbot_private.local_today(v_now)))
  where user_id = r.user_id and posting_id = r.posting_id returning * into n;
  perform jobbot_private.log_job_event(r, n, 'applied', v_now);
  return n.status;
end $$;

-- jobqueue.mark_not_interested
create function public.mark_not_interested(p_job_key text) returns text
  language plpgsql security invoker set search_path = ''
as $$
declare
  r public.user_jobs := jobbot_private.find_job(p_job_key);
  n public.user_jobs;
  v_now timestamptz := clock_timestamp();
  v_old text := btrim(r.fit_notes, E' \t\r\n\f\v');
begin
  if lower(btrim(r.status, E' \t\r\n\f\v')) in ('applied', 'applying') then
    raise exception 'row is %; cannot mark it not interested', quote_literal(r.status) using errcode = '55000';
  end if;
  update public.user_jobs set status = 'skip',
    fit_notes = case when left(v_old, 20) = 'user: not interested' then fit_notes
                     when v_old <> '' then 'user: not interested | ' || v_old
                     else 'user: not interested' end
  where user_id = r.user_id and posting_id = r.posting_id returning * into n;
  perform jobbot_private.log_job_event(r, n, 'skip', v_now);
  return n.status;
end $$;

-- jobqueue.mark_manual_only
create function public.mark_manual_only(p_job_key text) returns text
  language plpgsql security invoker set search_path = ''
as $$
declare
  r public.user_jobs := jobbot_private.find_job(p_job_key);
  n public.user_jobs;
  v_now timestamptz := clock_timestamp();
begin
  if lower(btrim(r.status, E' \t\r\n\f\v')) <> all (array['ready', 'rated', 'new', 'needs_human']) then
    raise exception 'row is %; only ready, rated, new, needs_human rows can be set manual', quote_literal(r.status)
      using errcode = '55000';
  end if;
  update public.user_jobs set status = 'manual',
    apply_notes = jobbot_private.note_join('manual:user'::text || jobbot_private.note_drop(r.apply_notes,
                                                                                    array['manual:', 'claimed:']))
  where user_id = r.user_id and posting_id = r.posting_id returning * into n;
  perform jobbot_private.log_job_event(r, n, 'manual', v_now);
  return n.status;
end $$;

-- jobqueue.mark_back_to_ready
create function public.back_to_ready(p_job_key text) returns text
  language plpgsql security invoker set search_path = ''
as $$
declare
  r public.user_jobs := jobbot_private.find_job(p_job_key);
  n public.user_jobs;
  v_now timestamptz := clock_timestamp();
begin
  if lower(btrim(r.status, E' \t\r\n\f\v')) <> all (array['manual', 'needs_human']) then
    raise exception 'row is %; only manual, needs_human rows can go back to ready', quote_literal(r.status)
      using errcode = '55000';
  end if;
  if exists (select 1 from unnest(jobbot_private.note_segments(r.apply_notes)) s where left(s, 9) = 'referral:') then
    raise exception 'a referral company''s job: ask for the referral and apply by hand' using errcode = '55000';
  end if;
  update public.user_jobs set status = 'ready', needs_human_reason = '',
    apply_notes = jobbot_private.note_join('ready:user'::text || jobbot_private.note_drop(
                    r.apply_notes, array['manual:', 'claimed:', 'ready:user']))
  where user_id = r.user_id and posting_id = r.posting_id returning * into n;
  perform jobbot_private.log_job_event(r, n, 'ready', v_now);
  return n.status;
end $$;

-- dashboard._do_undo + jobqueue.restore_row: the latest applied/skip/manual/ready event of the job (an undo after it
-- closes it), refused when the row's status is no longer that event's after_status.
create function public.undo_last(p_job_key text) returns text
  language plpgsql security invoker set search_path = ''
as $$
declare
  r public.user_jobs := jobbot_private.find_job(p_job_key);
  n public.user_jobs;
  v_now timestamptz := clock_timestamp();
  e record;
begin
  select ev.action, ev.detail into e
  from public.job_events ev
  where ev.job_key = p_job_key and ev.action in ('applied', 'skip', 'manual', 'ready', 'undo')
  order by ev.at desc, ev.id desc limit 1;
  if not found or e.action = 'undo' or jsonb_typeof(e.detail -> 'prior') is distinct from 'object' then
    raise exception 'nothing to undo for this row (only dashboard actions can be undone)' using errcode = '55000';
  end if;
  if lower(btrim(r.status, E' \t\r\n\f\v')) is distinct from (e.detail ->> 'after_status') then
    raise exception 'the row changed since that action; not undoing' using errcode = '55000';
  end if;
  update public.user_jobs set
    status = coalesce(e.detail -> 'prior' ->> 'status', status),
    fit_notes = coalesce(e.detail -> 'prior' ->> 'fit_notes', fit_notes),
    apply_notes = coalesce(e.detail -> 'prior' ->> 'apply_notes', apply_notes),
    applied_at = coalesce(e.detail -> 'prior' ->> 'applied_at', applied_at),
    needs_human_reason = coalesce(e.detail -> 'prior' ->> 'needs_human_reason', needs_human_reason)
  where user_id = r.user_id and posting_id = r.posting_id returning * into n;
  perform jobbot_private.log_job_event(r, n, 'undo', v_now, jsonb_build_object('restored', e.detail -> 'prior'));
  return n.status;
end $$;

-- ── grants: no anon, no public; the signed-in owner (aal2 by RLS) and the agent only ──────────────────────────────
do $$
declare f text;
begin
  foreach f in array array[
      'jobbot_private.to_num(text)', 'jobbot_private.to_ts(text)', 'jobbot_private.note_segments(text)',
      'jobbot_private.note_drop(text, text[])', 'jobbot_private.note_join(text[])',
      'jobbot_private.local_today(timestamptz)', 'jobbot_private.undo_cols(public.user_jobs)',
      'jobbot_private.iso_utc(timestamptz)', 'jobbot_private.find_job(text)',
      'jobbot_private.log_job_event(public.user_jobs, public.user_jobs, text, timestamptz, jsonb)',
      'public.mark_applied(text)', 'public.mark_not_interested(text)', 'public.mark_manual_only(text)',
      'public.back_to_ready(text)', 'public.undo_last(text)'] loop
    execute format('revoke all on function %s from public, anon, authenticated, service_role, jobbot_agent, '
                   'jobbot_scraper', f);
    execute format('grant execute on function %s to authenticated, jobbot_agent', f);
  end loop;
end $$;

-- ── jobs_board: one typed row per user_jobs row of the caller, no description ────────────────────────────────────
create view public.jobs_board with (security_invoker = true) as
select
  u.posting_id, p.job_key, p.company, p.title, p.location, p.region, p.url, p.ats, p.source, p.apply_channel,
  p.posted_at, p.scraped_at, p.salary_min, p.salary_max, p.salary_currency,
  u.status,
  jobbot_private.to_num(u.fit_score) as fit_score, jobbot_private.to_num(u.pay_score) as pay_score,
  jobbot_private.to_num(u.priority) as priority,
  u.fit_notes, u.must_haves, u.nice_to_haves, u.missing_reqs, u.tailor_decision, u.coverage, u.resume_file,
  u.cover_letter_file, u.apply_notes, u.needs_human_reason, u.confirmation, u.outcome, u.outcome_date, u.my_notes,
  u.rated_at,
  jobbot_private.to_ts(u.applied_at) as applied_at,
  btrim(u.hot, E' \t\r\n\f\v') <> '' as hot,
  u.archived_at is not null as archived,
  case
    when s.st in ('ready', 'manual') and btrim(u.hot, E' \t\r\n\f\v') <> '' then 'hot'
    when s.st in ('ready', 'manual') and jobbot_private.to_num(u.fit_score) >= t.top_fit_min then 'top_fit'
    when s.st = 'ready' then 'ready'
    when s.st = 'manual' then 'manual'
    when s.st = 'needs_human' then 'needs'
    when s.st = 'applied' then 'applied'
    when s.st = 'rated' and jobbot_private.to_num(u.fit_score) >= 5 then 'below'
    when s.st = 'new' then 'new'
    else 'other'
  end as section,
  u.version, u.updated_at
from public.user_jobs u
join public.postings p on p.id = u.posting_id
cross join lateral (select lower(btrim(u.status, E' \t\r\n\f\v')) as st) s
cross join (select coalesce(jobbot_private.to_num((select us.targets ->> 'top_fit_min' from public.user_settings us
                                                    limit 1)), 9) as top_fit_min) t;
revoke all on public.jobs_board from public, anon, authenticated, service_role, jobbot_scraper;
grant select on public.jobs_board to authenticated, jobbot_agent;

-- ── Realtime: change events for the tables the app watches (RLS filters them per user) ───────────────────────────
do $$
declare t text;
begin
  if exists (select from pg_publication where pubname = 'supabase_realtime') then
    foreach t in array array['user_jobs', 'questions', 'runs'] loop
      if not exists (select from pg_publication_tables
                     where pubname = 'supabase_realtime' and schemaname = 'public' and tablename = t) then
        execute format('alter publication supabase_realtime add table public.%I', t);
      end if;
    end loop;
  end if;
end $$;

insert into jobbot_private.schema_migrations (version) values ('20261227000200_web') on conflict do nothing;
