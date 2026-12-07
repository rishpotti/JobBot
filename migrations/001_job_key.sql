-- M1: key pending_jobs by job_key instead of (company, title).
-- Run once in the Supabase SQL editor. Safe to re-run.

alter table pending_jobs add column if not exists job_key text;

update pending_jobs set job_key = 'legacy:' || id where job_key is null;

alter table pending_jobs alter column job_key set not null;

-- PostgREST on_conflict=job_key needs a unique constraint on exactly this column.
do $$
begin
  if not exists (
    select 1 from pg_constraint
    where conname = 'pending_jobs_job_key_key' and conrelid = 'pending_jobs'::regclass
  ) then
    alter table pending_jobs add constraint pending_jobs_job_key_key unique (job_key);
  end if;
end $$;

alter table pending_jobs drop constraint if exists pending_jobs_company_title_key;

drop table if exists enriched_jobs cascade;
drop table if exists contacted_history cascade;
