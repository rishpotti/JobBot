-- Phase 3a follow-up (P3A-L-04): every section's count of the caller's active jobs in one call, instead of one exact
-- count request per section (9 parallel requests on each screen open). Runs as the caller over jobs_board, so RLS
-- and the aal2 policy apply exactly as for the list; sections with no rows are absent (the app reads them as 0).

create or replace function public.job_counts() returns jsonb
  language sql stable security invoker set search_path = ''
as $$
  select coalesce(jsonb_object_agg(s.section, s.n), '{}'::jsonb)
  from (select b.section, count(*) as n from public.jobs_board b where not b.archived group by b.section) s;
$$;

revoke all on function public.job_counts() from public, anon, authenticated, service_role, jobbot_agent, jobbot_scraper;
grant execute on function public.job_counts() to authenticated, jobbot_agent;

insert into jobbot_private.schema_migrations (version) values ('20261228000100_job_counts') on conflict do nothing;
