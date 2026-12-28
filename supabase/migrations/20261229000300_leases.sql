-- Phase 3c M: a database lease so Actions maintenance and the laptop's rating runs never write Jobs together.
-- No RLS and no table grants: the table is reachable only through the two security definer functions, which are
-- granted to jobbot_agent (the laptop) and jobbot_scraper (GitHub Actions) only. A lease is a name, a holder and an
-- expiry: a crashed holder frees it when its time runs out.
-- Grants check (phase 3c M): the maintenance steps (backfill text/links, reprioritize, archive) need select/update on
-- public.postings and public.user_jobs, select/insert on public.runs (+ its sequence) and usage on jobbot_private;
-- 20261227000100_jobs.sql already grants all of that to jobbot_scraper, so this migration adds no table grants.

create table if not exists jobbot_private.leases (
  name text primary key,
  holder text not null,
  expires_at timestamptz not null
);
revoke all on jobbot_private.leases from public, anon, authenticated, service_role, jobbot_agent, jobbot_scraper;

-- True when p_holder now holds the lease: it was free, expired, or already p_holder's (then it is extended).
create or replace function jobbot_private.take_lease(p_name text, p_holder text, p_minutes int)
  returns boolean
  language plpgsql security definer set search_path = ''
as $$
declare got text;
begin
  if coalesce(p_name, '') = '' or coalesce(p_holder, '') = '' then
    raise exception 'a lease needs a name and a holder' using errcode = '22023';
  end if;
  if p_minutes is null or p_minutes < 1 or p_minutes > 1440 then
    raise exception 'lease minutes must be between 1 and 1440' using errcode = '22023';
  end if;
  insert into jobbot_private.leases as l (name, holder, expires_at)
    values (p_name, p_holder, now() + make_interval(mins => p_minutes))
  on conflict (name) do update
    set holder = excluded.holder, expires_at = excluded.expires_at
    where l.holder = excluded.holder or l.expires_at <= now()
  returning l.holder into got;
  return got is not null;   -- no row returned: a live lease of someone else blocked the update
end $$;

-- Releases the lease only when p_holder holds it (anyone else's lease is left alone).
create or replace function jobbot_private.release_lease(p_name text, p_holder text)
  returns void
  language plpgsql security definer set search_path = ''
as $$
begin
  delete from jobbot_private.leases where name = p_name and holder = p_holder;
end $$;

revoke all on function jobbot_private.take_lease(text, text, int) from public, anon, authenticated, service_role,
  jobbot_agent, jobbot_scraper;
revoke all on function jobbot_private.release_lease(text, text) from public, anon, authenticated, service_role,
  jobbot_agent, jobbot_scraper;
grant execute on function jobbot_private.take_lease(text, text, int) to jobbot_agent, jobbot_scraper;
grant execute on function jobbot_private.release_lease(text, text) to jobbot_agent, jobbot_scraper;

insert into jobbot_private.schema_migrations (version) values ('20261229000300_leases') on conflict do nothing;
