-- Phase 3c F (speed): everything the job drawer shows in ONE call instead of three sequential ones (full row, documents
-- list, description), and a lean batch variant for prefetching the top rows of a list in one request.
-- Both run as the caller (security invoker): RLS and the aal2 policy apply exactly as for jobs_board, documents and
-- postings, so another user's job returns null / is left out. No document bytes (the documents table has no grant on
-- `content` for the web role anyway); only the metadata the drawer lists.

create or replace function public.job_detail(p_job_key text) returns jsonb
  language sql stable security invoker set search_path = ''
as $$
  select jsonb_build_object(
    'row', to_jsonb(b),
    'documents', coalesce((select jsonb_agg(jsonb_build_object('id', d.id, 'job_key', d.job_key, 'kind', d.kind,
                                                               'file_name', d.file_name, 'size', d.size,
                                                               'updated_at', d.updated_at) order by d.kind)
                           from public.documents d where d.job_key = b.job_key), '[]'::jsonb),
    'description', coalesce((select p.description from public.postings p where p.id = b.posting_id), ''))
  from public.jobs_board b
  where b.job_key = p_job_key
  order by b.archived
  limit 1
$$;

-- The same for several keys (at most 25), without the description: one request fills the drawer cache for the rows
-- at the top of a list. The active row of a key wins over its archived twin, as in job_detail.
create or replace function public.job_details(p_job_keys text[]) returns jsonb
  language sql stable security invoker set search_path = ''
as $$
  select coalesce(jsonb_agg(jsonb_build_object(
    'row', to_jsonb(r),
    'documents', coalesce((select jsonb_agg(jsonb_build_object('id', d.id, 'job_key', d.job_key, 'kind', d.kind,
                                                               'file_name', d.file_name, 'size', d.size,
                                                               'updated_at', d.updated_at) order by d.kind)
                           from public.documents d where d.job_key = r.job_key), '[]'::jsonb))
    order by r.job_key), '[]'::jsonb)
  from (select distinct on (b.job_key) b.*
        from public.jobs_board b
        where b.job_key = any (p_job_keys[1:25])
        order by b.job_key, b.archived) r
$$;

revoke all on function public.job_detail(text) from public, anon, authenticated, service_role, jobbot_agent, jobbot_scraper;
grant execute on function public.job_detail(text) to authenticated;
revoke all on function public.job_details(text[]) from public, anon, authenticated, service_role, jobbot_agent, jobbot_scraper;
grant execute on function public.job_details(text[]) to authenticated;

insert into jobbot_private.schema_migrations (version) values ('20261229000500_job_detail') on conflict do nothing;
