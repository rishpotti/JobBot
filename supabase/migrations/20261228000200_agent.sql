-- Phase 3b: run everything from the phone. The command queue (commands + queue_command / cancel_command), the laptop
-- agent's heartbeat row (agents), in-app approvals the user answers in the web app (approvals + answer_approval; the
-- submit gate checks them at click time), screenshots and resume/cover-letter PDFs as bytea behind RPCs.
--
-- Security shape: the agent's role can never answer or alter an approval's verdict (column grants + the approvals_guard
-- trigger), so only the signed-in owner (aal2) can produce a "go". The public functions run as the caller (security
-- invoker; RLS and aal2 apply) and do the validation; the few writes `authenticated` has no table grant for go through
-- small SECURITY DEFINER helpers in jobbot_private that re-check the caller (aal2 owner) themselves. The two byte
-- readers (approval_screenshot, document_content) are definer too: `authenticated` has no grant on the byte columns.

-- ── helpers ─────────────────────────────────────────────────────────────────────────────────────────────────────
-- The acting owner: the agent login's linked owner, or the signed-in user when the session is aal2; else null.
create function jobbot_private.caller_id() returns uuid
  language sql stable set search_path = ''
as $$
  select case when session_user in ('jobbot_agent', 'jobbot_scraper') then jobbot_private.current_user_id()
              when (select auth.jwt() ->> 'aal') = 'aal2' then auth.uid() end
$$;

create function jobbot_private.touch_updated_at() returns trigger
  language plpgsql set search_path = ''
as $$
begin
  new.updated_at := now();
  return new;
end $$;

-- ── commands ────────────────────────────────────────────────────────────────────────────────────────────────────
alter table public.commands
  add column agent_id text,
  add column error text not null default '',
  add column cancel_requested boolean not null default false,
  add column updated_at timestamptz not null default now(),
  add constraint commands_kind_check check (kind in ('apply', 'tailor', 'rate', 'pause', 'resume')),
  add constraint commands_status_check
    check (status in ('queued', 'running', 'done', 'failed', 'cancelled', 'expired'));
create trigger commands_touch before update on public.commands
  for each row execute function jobbot_private.touch_updated_at();
create index commands_user_status on public.commands (user_id, status, created_at);

revoke all on public.commands from public, anon, authenticated, service_role, jobbot_agent, jobbot_scraper;
grant select on public.commands to authenticated;
grant select on public.commands to jobbot_agent;
grant update (status, picked_at, finished_at, result, error, agent_id, updated_at) on public.commands to jobbot_agent;

-- ── agents ──────────────────────────────────────────────────────────────────────────────────────────────────────
alter table public.agents
  add column host text not null default '',
  add column paused boolean not null default false,
  add column paused_until timestamptz,
  add column running jsonb not null default '[]'::jsonb,   -- [{command_id, kind, started_at, job_keys}]
  add column info jsonb not null default '{}'::jsonb;
revoke all on public.agents from public, anon, authenticated, service_role, jobbot_agent, jobbot_scraper;
grant select on public.agents to authenticated;
grant select, insert, update on public.agents to jobbot_agent;

-- ── approvals ───────────────────────────────────────────────────────────────────────────────────────────────────
create table public.approvals (
  id bigint generated always as identity primary key,
  user_id uuid not null default jobbot_private.current_user_id() references auth.users (id) on delete cascade,
  command_id bigint references public.commands (id) on delete set null,
  job_key text not null,
  kind text not null check (kind in ('submit', 'question', 'confirm')),
  title text not null check (length(title) <= 300),
  body text not null default '' check (length(body) <= 20000),
  options jsonb not null default '[]'::jsonb,
  has_screenshot boolean not null default false,
  status text not null default 'pending' check (status in ('pending', 'answered', 'expired', 'cancelled')),
  verdict text check (verdict in ('go', 'fix', 'skip', 'answer', 'yes', 'no')),
  answer text not null default '' check (length(answer) <= 2000),
  answered_at timestamptz,
  answered_by text not null default '',
  consumed_at timestamptz,
  voided_at timestamptz,
  created_at timestamptz not null default now(),
  expires_at timestamptz not null default now() + interval '2 hours'
);
create index approvals_user_status on public.approvals (user_id, status, created_at desc);
create index approvals_command on public.approvals (command_id) where command_id is not null;

-- The agent may create approvals and close them, never answer them: any change to the answer columns, status
-- `answered`, a second consumed_at, or consuming anything but an answered go raises 42501. (The definer helper that
-- answers on the owner's behalf runs as the table owner, outside this check.)
create function jobbot_private.approvals_guard() returns trigger
  language plpgsql set search_path = ''
as $$
begin
  if current_user in ('jobbot_agent', 'jobbot_scraper') or session_user in ('jobbot_agent', 'jobbot_scraper') then
    if tg_op = 'INSERT' then
      if new.status <> 'pending' or new.verdict is not null or new.answer <> '' or new.answered_at is not null
         or new.answered_by <> '' or new.consumed_at is not null or new.voided_at is not null then
        raise exception 'an approval is created pending and unanswered' using errcode = '42501';
      end if;
      return new;
    end if;
    if new.verdict is distinct from old.verdict or new.answer is distinct from old.answer
       or new.answered_at is distinct from old.answered_at or new.answered_by is distinct from old.answered_by
       or new.user_id is distinct from old.user_id or new.job_key is distinct from old.job_key
       or new.kind is distinct from old.kind then
      raise exception 'the agent cannot answer or alter an approval' using errcode = '42501';
    end if;
    if new.status is distinct from old.status
       and not (old.status = 'pending' and new.status in ('expired', 'cancelled')) then
      raise exception 'the agent can only expire or cancel a pending approval' using errcode = '42501';
    end if;
    if new.consumed_at is distinct from old.consumed_at
       and (old.consumed_at is not null or new.consumed_at is null or old.status <> 'answered'
            or old.kind <> 'submit' or old.verdict is distinct from 'go' or old.answered_by <> 'web'
            or old.voided_at is not null) then
      raise exception 'only an unconsumed, unvoided submit go answered in the web app can be consumed, once'
        using errcode = '42501';
    end if;
    -- voiding (the session ended): once, only on an answered approval, never undone
    if new.voided_at is distinct from old.voided_at
       and (old.voided_at is not null or new.voided_at is null or old.status <> 'answered') then
      raise exception 'an answered approval can be voided once, never un-voided' using errcode = '42501';
    end if;
  end if;
  return new;
end $$;
create trigger approvals_guard before insert or update on public.approvals
  for each row execute function jobbot_private.approvals_guard();

revoke all on public.approvals from public, anon, authenticated, service_role, jobbot_agent, jobbot_scraper;
grant select on public.approvals to authenticated, jobbot_agent;
grant insert (command_id, job_key, kind, title, body, options, has_screenshot, expires_at)
  on public.approvals to jobbot_agent;
grant update (status, consumed_at, voided_at) on public.approvals to jobbot_agent;
revoke all on sequence public.approvals_id_seq from public, anon, authenticated, service_role, jobbot_scraper;
grant usage on sequence public.approvals_id_seq to jobbot_agent;

-- ── approval_media (screenshots; not in the realtime publication, no grant for authenticated) ──────────────────────
create table public.approval_media (
  approval_id bigint primary key references public.approvals (id) on delete cascade,
  user_id uuid not null default jobbot_private.current_user_id() references auth.users (id) on delete cascade,
  screenshot bytea not null check (octet_length(screenshot) <= 1572864),
  mime text not null default 'image/png'
);
revoke all on public.approval_media from public, anon, authenticated, service_role, jobbot_agent, jobbot_scraper;
grant select, insert on public.approval_media to jobbot_agent;

-- ── documents (resume / cover letter PDFs; not in the realtime publication) ──────────────────────────────────────
create table public.documents (
  id bigint generated always as identity primary key,
  user_id uuid not null default jobbot_private.current_user_id() references auth.users (id) on delete cascade,
  job_key text not null,
  kind text not null check (kind in ('resume', 'cover_letter')),
  file_name text not null,
  sha256 text not null,
  size integer not null,
  content bytea not null check (octet_length(content) <= 2097152),
  updated_at timestamptz not null default now(),
  unique (user_id, job_key, kind)
);
create trigger documents_touch before update on public.documents
  for each row execute function jobbot_private.touch_updated_at();
revoke all on public.documents from public, anon, authenticated, service_role, jobbot_agent, jobbot_scraper;
grant select (id, user_id, job_key, kind, file_name, sha256, size, updated_at) on public.documents to authenticated;
grant select, insert, update, delete on public.documents to jobbot_agent;
revoke all on sequence public.documents_id_seq from public, anon, authenticated, service_role, jobbot_scraper;
grant usage on sequence public.documents_id_seq to jobbot_agent;

-- ── row level security (same owner + restrictive aal2 pattern as the foundation) ───────────────────────────────────
do $$
declare t text;
begin
  foreach t in array array['approvals', 'approval_media', 'documents'] loop
    execute format('alter table public.%I enable row level security', t);
    execute format($f$create policy aal2_only on public.%I as restrictive for all to authenticated
                      using ((select auth.jwt() ->> 'aal') = 'aal2')$f$, t);
  end loop;
end $$;
create policy owner_select on public.approvals for select to authenticated using (user_id = (select auth.uid()));
create policy agent_select on public.approvals for select to jobbot_agent
  using (user_id = (select jobbot_private.current_user_id()));
create policy agent_insert on public.approvals for insert to jobbot_agent
  with check (user_id = (select jobbot_private.current_user_id()));
create policy agent_update on public.approvals for update to jobbot_agent
  using (user_id = (select jobbot_private.current_user_id()))
  with check (user_id = (select jobbot_private.current_user_id()));
create policy agent_select on public.approval_media for select to jobbot_agent
  using (user_id = (select jobbot_private.current_user_id()));
create policy agent_insert on public.approval_media for insert to jobbot_agent
  with check (user_id = (select jobbot_private.current_user_id()));
create policy owner_select on public.documents for select to authenticated using (user_id = (select auth.uid()));
create policy agent_all on public.documents for all to jobbot_agent
  using (user_id = (select jobbot_private.current_user_id()))
  with check (user_id = (select jobbot_private.current_user_id()));

-- ── definer helpers: the only writes `authenticated` gets (each re-checks the aal2 owner itself) ────────────────
create function jobbot_private.insert_command(p_kind text, p_payload jsonb) returns public.commands
  language plpgsql security definer set search_path = ''
as $$
declare r public.commands; v_uid uuid := jobbot_private.caller_id();
begin
  if v_uid is null then
    raise exception 'sign in with a second factor first' using errcode = '42501';
  end if;
  insert into public.commands (user_id, kind, payload) values (v_uid, p_kind, p_payload) returning * into r;
  return r;
end $$;

create function jobbot_private.cancel_command_w(p_id bigint) returns public.commands
  language plpgsql security definer set search_path = ''
as $$
declare r public.commands; v_uid uuid := jobbot_private.caller_id();
begin
  if v_uid is null then
    raise exception 'sign in with a second factor first' using errcode = '42501';
  end if;
  update public.commands set status = 'cancelled', finished_at = now()
  where id = p_id and user_id = v_uid and status = 'queued' returning * into r;
  if found then return r; end if;
  update public.commands set cancel_requested = true
  where id = p_id and user_id = v_uid and status = 'running' returning * into r;
  if found then return r; end if;
  raise exception 'command % is not queued or running', p_id using errcode = '55000';
end $$;

create function jobbot_private.answer_approval_w(p_id bigint, p_verdict text, p_answer text) returns public.approvals
  language plpgsql security definer set search_path = ''
as $$
declare r public.approvals; v_uid uuid := jobbot_private.caller_id();
begin
  if v_uid is null then
    raise exception 'sign in with a second factor first' using errcode = '42501';
  end if;
  update public.approvals
  set status = 'answered', verdict = p_verdict, answer = p_answer, answered_at = now(), answered_by = 'web'
  where id = p_id and user_id = v_uid and status = 'pending' and expires_at > now() returning * into r;
  if not found then
    raise exception 'approval % is no longer pending', p_id using errcode = '55000';
  end if;
  return r;
end $$;

-- ── queue_command ───────────────────────────────────────────────────────────────────────────────────────────────
create function public.queue_command(p_kind text, p_payload jsonb) returns public.commands
  language plpgsql security invoker set search_path = ''
as $$
declare
  c_key_re constant text := '^[A-Za-z0-9][A-Za-z0-9:._/%?=~+-]*$';
  v_in jsonb := coalesce(p_payload, '{}'::jsonb);
  v_out jsonb;
  v_allowed text[];
  v_keys text[] := '{}';
  v_n numeric;
  v_hours numeric;
  v_bad text;
  v_uid uuid := jobbot_private.caller_id();
  r public.commands;
begin
  if v_uid is null then
    raise exception 'sign in with a second factor first' using errcode = '42501';
  end if;
  if p_kind is null or p_kind not in ('apply', 'tailor', 'rate', 'pause', 'resume') then
    raise exception 'unknown command kind %', quote_nullable(p_kind) using errcode = '22023';
  end if;
  if jsonb_typeof(v_in) <> 'object' then
    raise exception 'payload must be a JSON object' using errcode = '22023';
  end if;
  v_allowed := case p_kind when 'apply' then array['n', 'job_keys', 'dry'] when 'tailor' then array['job_keys', 'force']
                           when 'rate' then array['fresh'] when 'pause' then array['hours'] else array[]::text[] end;
  select k into v_bad from jsonb_object_keys(v_in) k where k <> all (v_allowed) limit 1;
  if v_bad is not null then
    raise exception 'unknown payload key %', quote_literal(v_bad) using errcode = '22023';
  end if;

  if p_kind in ('apply', 'tailor') and v_in ? 'job_keys' then
    if jsonb_typeof(v_in -> 'job_keys') <> 'array' then
      raise exception 'job_keys must be an array' using errcode = '22023';
    end if;
    if exists (select 1 from jsonb_array_elements(v_in -> 'job_keys') e
               where jsonb_typeof(e) <> 'string' or (e #>> '{}') !~ c_key_re
                     or length(e #>> '{}') > 300) then
      raise exception 'job_keys must be strings of 1-300 allowed characters' using errcode = '22023';
    end if;
    select coalesce(array_agg(x order by o), '{}') into v_keys
    from (select distinct on (x) x, o from jsonb_array_elements_text(v_in -> 'job_keys') with ordinality t(x, o)
          order by x, o) d;
  end if;

  if p_kind = 'apply' then
    if v_in ? 'n' then
      if jsonb_typeof(v_in -> 'n') <> 'number' then
        raise exception 'n must be a whole number' using errcode = '22023';
      end if;
      v_n := (v_in ->> 'n')::numeric;
    elsif cardinality(v_keys) > 0 then
      v_n := cardinality(v_keys);
    else
      raise exception 'apply needs n or job_keys' using errcode = '22023';
    end if;
    if v_n <> trunc(v_n) or v_n < 1 or v_n > 10 then
      raise exception 'n must be a whole number from 1 to 10' using errcode = '22023';
    end if;
    if cardinality(v_keys) > 10 then
      raise exception 'at most 10 job_keys' using errcode = '22023';
    end if;
    if v_n < cardinality(v_keys) then
      raise exception 'n must be at least the number of job_keys' using errcode = '22023';
    end if;
    if v_in ? 'dry' and jsonb_typeof(v_in -> 'dry') <> 'boolean' then
      raise exception 'dry must be true or false' using errcode = '22023';
    end if;
    v_out := jsonb_build_object('n', v_n::int, 'job_keys', to_jsonb(v_keys),
                                'dry', coalesce((v_in ->> 'dry')::boolean, false));
  elsif p_kind = 'tailor' then
    if cardinality(v_keys) not between 1 and 25 then
      raise exception 'tailor needs 1 to 25 job_keys' using errcode = '22023';
    end if;
    if v_in ? 'force' and jsonb_typeof(v_in -> 'force') <> 'boolean' then
      raise exception 'force must be true or false' using errcode = '22023';
    end if;
    v_out := jsonb_build_object('job_keys', to_jsonb(v_keys), 'force', coalesce((v_in ->> 'force')::boolean, false));
  elsif p_kind = 'rate' then
    if v_in ? 'fresh' and jsonb_typeof(v_in -> 'fresh') <> 'boolean' then
      raise exception 'fresh must be true or false' using errcode = '22023';
    end if;
    v_out := jsonb_build_object('fresh', coalesce((v_in ->> 'fresh')::boolean, false));
  elsif p_kind = 'pause' then
    if v_in ? 'hours' and jsonb_typeof(v_in -> 'hours') not in ('number', 'null') then
      raise exception 'hours must be a number or null' using errcode = '22023';
    end if;
    v_hours := case when jsonb_typeof(v_in -> 'hours') = 'number' then (v_in ->> 'hours')::numeric end;
    if v_hours is not null and (v_hours < 0.5 or v_hours > 168) then
      raise exception 'hours must be from 0.5 to 168' using errcode = '22023';
    end if;
    v_out := jsonb_build_object('hours', v_hours);
  else
    v_out := '{}'::jsonb;
  end if;

  select x into v_bad from unnest(v_keys) x
  where not exists (select 1 from public.user_jobs u join public.postings p on p.id = u.posting_id
                    where p.job_key = x and u.archived_at is null) limit 1;
  if v_bad is not null then
    raise exception 'job_key % not found', quote_literal(v_bad) using errcode = 'P0002';
  end if;

  perform pg_advisory_xact_lock(hashtextextended('queue_command:' || v_uid::text, 0));
  select * into r from public.commands where kind = p_kind and status = 'queued' and payload = v_out
  order by id limit 1;
  if found then return r; end if;
  if (select count(*) from public.commands where status = 'queued') >= 20 then
    raise exception 'too many queued commands (20); cancel or wait' using errcode = '54000';
  end if;

  r := jobbot_private.insert_command(p_kind, v_out);
  if cardinality(v_keys) = 0 then
    insert into public.job_events (job_key, action, actor, detail, at)
    values ('', 'queue:' || p_kind, 'web', jsonb_build_object('command_id', r.id), clock_timestamp());
  else
    insert into public.job_events (job_key, action, actor, detail, at)
    select x, 'queue:' || p_kind, 'web', jsonb_build_object('command_id', r.id), clock_timestamp()
    from unnest(v_keys) x;
  end if;
  return r;
end $$;

create function public.cancel_command(p_id bigint) returns public.commands
  language plpgsql security invoker set search_path = ''
as $$
begin
  if not exists (select 1 from public.commands where id = p_id) then
    raise exception 'command % not found', p_id using errcode = 'P0002';
  end if;
  return jobbot_private.cancel_command_w(p_id);
end $$;

-- ── answer_approval ─────────────────────────────────────────────────────────────────────────────────────────────
-- Note: an expired pending approval raises 55000 and so rolls its own `expired` update back; the agent expires stale
-- pending rows (remote.create_approval / close_approvals) and the answer can never be recorded after expires_at.
create function public.answer_approval(p_id bigint, p_verdict text, p_answer text default '')
  returns public.approvals
  language plpgsql security invoker set search_path = ''
as $$
declare
  v_answer text := btrim(coalesce(p_answer, ''));
  r public.approvals;
begin
  select * into r from public.approvals where id = p_id;
  if not found then
    raise exception 'approval % not found', p_id using errcode = 'P0002';
  end if;
  if length(v_answer) > 2000 then
    raise exception 'answer is longer than 2000 characters' using errcode = '22023';
  end if;
  if r.status <> 'pending' then
    raise exception 'approval % is already %', p_id, r.status using errcode = '55000';
  end if;
  if r.expires_at <= now() then
    raise exception 'approval % has expired', p_id using errcode = '55000';
  end if;
  if p_verdict is null or p_verdict <> all (case r.kind when 'submit' then array['go', 'fix', 'skip']
                                                       when 'question' then array['answer', 'skip']
                                                       else array['yes', 'no'] end) then
    raise exception 'verdict % is not allowed for a % approval', quote_nullable(p_verdict), r.kind
      using errcode = '22023';
  end if;
  if p_verdict in ('fix', 'answer') and v_answer = '' then
    raise exception 'a % needs an answer', p_verdict using errcode = '22023';
  end if;
  r := jobbot_private.answer_approval_w(p_id, p_verdict, v_answer);
  insert into public.job_events (job_key, action, actor, detail, at)
  values (r.job_key, 'approval:' || p_verdict, 'web', jsonb_build_object('approval_id', r.id), clock_timestamp());
  return r;
end $$;

-- ── byte readers (definer: `authenticated` has no grant on the byte columns; each checks the owner itself) ─────────
create function public.approval_screenshot(p_id bigint) returns text
  language sql stable security definer set search_path = ''
as $$
  select 'data:' || m.mime || ';base64,' || replace(encode(m.screenshot, 'base64'), E'\n', '')
  from public.approval_media m join public.approvals a on a.id = m.approval_id
  where m.approval_id = p_id and a.user_id = jobbot_private.caller_id() and m.user_id = a.user_id
$$;

create function public.document_content(p_id bigint) returns text
  language sql stable security definer set search_path = ''
as $$
  select replace(encode(d.content, 'base64'), E'\n', '')
  from public.documents d where d.id = p_id and d.user_id = jobbot_private.caller_id()
$$;

-- ── grants: per function, nothing for anon or public ──────────────────────────────────────────────────────────────
do $$
declare f text; g text;
begin
  foreach f in array array[
      'jobbot_private.caller_id()', 'jobbot_private.touch_updated_at()', 'jobbot_private.approvals_guard()',
      'jobbot_private.insert_command(text, jsonb)', 'jobbot_private.cancel_command_w(bigint)',
      'jobbot_private.answer_approval_w(bigint, text, text)',
      'public.queue_command(text, jsonb)', 'public.cancel_command(bigint)',
      'public.answer_approval(bigint, text, text)', 'public.approval_screenshot(bigint)',
      'public.document_content(bigint)'] loop
    execute format('revoke all on function %s from public, anon, authenticated, service_role, jobbot_agent, '
                   'jobbot_scraper', f);
    g := case when f in ('jobbot_private.caller_id()', 'public.approval_screenshot(bigint)',
                         'public.document_content(bigint)') then 'authenticated, jobbot_agent'
              when f in ('jobbot_private.touch_updated_at()', 'jobbot_private.approvals_guard()') then null
              else 'authenticated' end;
    if g is not null then
      execute format('grant execute on function %s to %s', f, g);
    end if;
  end loop;
end $$;

-- ── Realtime ────────────────────────────────────────────────────────────────────────────────────────────────────
do $$
declare t text;
begin
  if exists (select from pg_publication where pubname = 'supabase_realtime') then
    foreach t in array array['commands', 'approvals'] loop
      if not exists (select from pg_publication_tables
                     where pubname = 'supabase_realtime' and schemaname = 'public' and tablename = t) then
        execute format('alter publication supabase_realtime add table public.%I', t);
      end if;
    end loop;
  end if;
end $$;

insert into jobbot_private.schema_migrations (version) values ('20261228000200_agent') on conflict do nothing;
