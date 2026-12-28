-- Phase 3c P: web push. One row per browser/device the signed-in owner enabled notifications on. The laptop (jobbot_agent)
-- reads them to send, stamps the outcome and deletes endpoints the push service reports gone (404/410); it can never
-- insert one (only the signed-in owner, aal2, registers a device). Payloads carry title, short message and a URL only.

create table public.push_subscriptions (
  id bigint generated always as identity primary key,
  user_id uuid not null default jobbot_private.current_user_id() references auth.users (id) on delete cascade,
  endpoint text not null unique check (length(endpoint) between 1 and 2048),
  p256dh text not null check (length(p256dh) between 1 and 256),
  auth text not null check (length(auth) between 1 and 256),
  user_agent text not null default '' check (length(user_agent) <= 512),
  created_at timestamptz not null default now(),
  last_ok_at timestamptz,
  failures int not null default 0
);
create index push_subscriptions_user on public.push_subscriptions (user_id);

alter table public.push_subscriptions enable row level security;
revoke all on public.push_subscriptions from public, anon, authenticated, service_role, jobbot_agent, jobbot_scraper;
revoke all on sequence public.push_subscriptions_id_seq from public, anon, authenticated, service_role, jobbot_agent,
  jobbot_scraper;

grant select, insert, delete on public.push_subscriptions to authenticated;
grant update (p256dh, auth, user_agent) on public.push_subscriptions to authenticated;   -- re-subscribe upsert
grant usage on sequence public.push_subscriptions_id_seq to authenticated;
grant select, delete on public.push_subscriptions to jobbot_agent;
grant update (last_ok_at, failures) on public.push_subscriptions to jobbot_agent;

create policy aal2_only on public.push_subscriptions as restrictive for all to authenticated
  using ((select auth.jwt() ->> 'aal') = 'aal2');
create policy owner_select on public.push_subscriptions for select to authenticated
  using (user_id = (select auth.uid()));
create policy owner_insert on public.push_subscriptions for insert to authenticated
  with check (user_id = (select auth.uid()));
create policy owner_update on public.push_subscriptions for update to authenticated
  using (user_id = (select auth.uid())) with check (user_id = (select auth.uid()));
create policy owner_delete on public.push_subscriptions for delete to authenticated
  using (user_id = (select auth.uid()));
create policy agent_select on public.push_subscriptions for select to jobbot_agent
  using (user_id = (select jobbot_private.current_user_id()));
create policy agent_update on public.push_subscriptions for update to jobbot_agent
  using (user_id = (select jobbot_private.current_user_id()))
  with check (user_id = (select jobbot_private.current_user_id()));
create policy agent_delete on public.push_subscriptions for delete to jobbot_agent
  using (user_id = (select jobbot_private.current_user_id()));

-- Register (or refresh) this device. security invoker: RLS and aal2 apply.
create function public.save_push_subscription(p_endpoint text, p_p256dh text, p_auth text, p_user_agent text)
  returns void
  language plpgsql security invoker set search_path = ''
as $$
begin
  if btrim(coalesce(p_endpoint, '')) = '' or coalesce(p_p256dh, '') = '' or coalesce(p_auth, '') = '' then
    raise exception 'endpoint, p256dh and auth are required' using errcode = '22023';
  end if;
  -- only the known push services (https, no userinfo, port 443 at most): a stored endpoint is a URL the laptop POSTs to
  if lower(btrim(p_endpoint)) !~ ('^https://(fcm\.googleapis\.com|updates\.push\.services\.mozilla\.com'
      || '|([a-z0-9-]+\.)*push\.apple\.com|([a-z0-9-]+\.)+notify\.windows\.com|([a-z0-9-]+\.)+wns\.windows\.com)'
      || '(:443)?(/|$)') then
    raise exception 'endpoint must be an https URL of a known push service' using errcode = '22023';
  end if;
  insert into public.push_subscriptions (endpoint, p256dh, auth, user_agent)
  values (btrim(p_endpoint), p_p256dh, p_auth, left(coalesce(p_user_agent, ''), 512))
  on conflict (endpoint) do update
    set p256dh = excluded.p256dh, auth = excluded.auth, user_agent = excluded.user_agent;
end $$;
revoke all on function public.save_push_subscription(text, text, text, text)
  from public, anon, authenticated, service_role, jobbot_agent, jobbot_scraper;
grant execute on function public.save_push_subscription(text, text, text, text) to authenticated;

create function public.delete_push_subscription(p_endpoint text) returns void
  language sql security invoker set search_path = ''
as $$
  delete from public.push_subscriptions where endpoint = p_endpoint;
$$;
revoke all on function public.delete_push_subscription(text)
  from public, anon, authenticated, service_role, jobbot_agent, jobbot_scraper;
grant execute on function public.delete_push_subscription(text) to authenticated;

select jobbot_private.grant_backup_policies();

insert into jobbot_private.schema_migrations (version) values ('20261229000400_push') on conflict do nothing;
