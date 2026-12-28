-- Phase 3c: the read-only backup login. `jobbot_backup` is what the nightly pg_dump (GitHub Actions) connects as; it
-- can read every table in `public` and `jobbot_private` and can change nothing (select only; no insert/update/delete/
-- truncate, no sequence usage). The login and its password are set by `python -m scripts.db setup-backup`, not here.
--
-- Row level security is on for every table, so each one needs a select policy for the role or pg_dump
-- (--enable-row-security) would see zero rows. `jobbot_private.grant_backup_policies()` creates that policy
-- (`backup_select`, `for select to jobbot_backup using (true)`) on every RLS table of both schemas and re-grants select
-- on all tables and sequences. It is idempotent. EVERY LATER MIGRATION THAT CREATES A TABLE WITH ROW LEVEL SECURITY
-- MUST END WITH `select jobbot_private.grant_backup_policies();` (default privileges already cover the grants for
-- tables created by the migrating role, but not the policies). It does not depend on any particular table existing.
-- Plain SQL: runs on Supabase and on plain Postgres 16 + supabase/tests/shim.sql.

do $$
begin
  if not exists (select from pg_roles where rolname = 'jobbot_backup') then
    create role jobbot_backup nologin noinherit;
  end if;
end $$;

-- a long dump must not hit a role-level statement timeout
alter role jobbot_backup set statement_timeout = 0;

grant usage on schema public, jobbot_private to jobbot_backup;

create function jobbot_private.grant_backup_policies() returns void
  language plpgsql security invoker set search_path = ''
as $$
declare
  r record;
begin
  execute 'grant select on all tables in schema public to jobbot_backup';
  execute 'grant select on all tables in schema jobbot_private to jobbot_backup';
  execute 'grant select on all sequences in schema public to jobbot_backup';
  execute 'grant select on all sequences in schema jobbot_private to jobbot_backup';
  for r in select schemaname, tablename from pg_catalog.pg_tables
           where rowsecurity and schemaname in ('public', 'jobbot_private') loop
    execute format('drop policy if exists backup_select on %I.%I', r.schemaname, r.tablename);
    execute format('create policy backup_select on %I.%I for select to jobbot_backup using (true)',
                   r.schemaname, r.tablename);
  end loop;
end $$;
revoke all on function jobbot_private.grant_backup_policies() from public, anon, authenticated, service_role,
  jobbot_agent, jobbot_scraper;

-- tables and sequences created later by the migrating role are readable without another grant
alter default privileges in schema public grant select on tables to jobbot_backup;
alter default privileges in schema public grant select on sequences to jobbot_backup;
alter default privileges in schema jobbot_private grant select on tables to jobbot_backup;
alter default privileges in schema jobbot_private grant select on sequences to jobbot_backup;

select jobbot_private.grant_backup_policies();

insert into jobbot_private.schema_migrations (version) values ('20261229000200_backup') on conflict do nothing;
