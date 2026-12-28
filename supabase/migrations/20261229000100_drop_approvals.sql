-- Phase 3c: remove the in-app approval path (P3B-D-01). Submit approvals are answered in the Claude app over Remote
-- Control, so the approvals tables, their guard and the answering functions are dropped. Kept: commands, agents,
-- documents, queue_command, cancel_command, document_content. Drop order: realtime publication membership, functions
-- (they return/read the tables), then tables (which take their indexes, trigger, policies and grants with them),
-- then the trigger function.

do $$
begin
  if exists (select from pg_publication where pubname = 'supabase_realtime')
     and exists (select from pg_publication_tables
                 where pubname = 'supabase_realtime' and schemaname = 'public' and tablename = 'approvals') then
    alter publication supabase_realtime drop table public.approvals;
  end if;
end $$;

drop function if exists public.answer_approval(bigint, text, text);
drop function if exists public.approval_screenshot(bigint);
drop function if exists jobbot_private.answer_approval_w(bigint, text, text);

drop table if exists public.approval_media;
drop table if exists public.approvals;  -- also drops approvals_guard trigger, policies, indexes, identity sequence

drop function if exists jobbot_private.approvals_guard();

insert into jobbot_private.schema_migrations (version) values ('20261229000100_drop_approvals') on conflict do nothing;
