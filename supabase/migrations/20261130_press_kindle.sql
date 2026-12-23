-- Send to Kindle. One person has it (profiles.kindle), not the group.
--
--   profiles.kindle        who gets the button. Only the chat owner for now.
--   kindle_sends           the queue. The app asks through press_send_to_kindle;
--                          kindle/sender.py on the Beelink builds an EPUB from
--                          the cached article and emails it to the Kindle. The
--                          Kindle address and the mail login live on the box,
--                          never here.
--   press_send_to_kindle   the only way a row gets in.

alter table public.profiles add column if not exists kindle boolean not null default false;
update public.profiles set kindle = true where is_me and not kindle;

create table if not exists public.kindle_sends (
  id            uuid primary key default gen_random_uuid(),
  article_id    uuid not null references public.articles (id) on delete cascade,
  profile_id    uuid not null references public.profiles (id),
  status        text not null default 'pending' check (status in ('pending', 'sent', 'failed')),
  attempts      integer not null default 0,
  error         text,                              -- why it failed, in plain words
  note          text,                              -- what went out: file, size, pictures
  requested_at  timestamptz not null default now(),
  sent_at       timestamptz
);
create index if not exists kindle_sends_pending_idx on public.kindle_sends (requested_at) where status = 'pending';
create index if not exists kindle_sends_mine_idx on public.kindle_sends (profile_id, article_id, requested_at desc);

alter table public.kindle_sends enable row level security;
revoke all on public.kindle_sends from anon, authenticated;
grant select on public.kindle_sends to authenticated;
drop policy if exists kindle_sends_sel on public.kindle_sends;
create policy kindle_sends_sel on public.kindle_sends for select to authenticated
  using (profile_id = (select public.press_me()));

-- Queue one article for my Kindle. A send already waiting is reused, so a
-- double tap is one email. Sending something already sent is allowed: that
-- is a deliberate second tap in the app.
create or replace function public.press_send_to_kindle(p_article_id uuid)
returns uuid
language plpgsql security definer set search_path = public, pg_temp as $$
declare
  me  uuid := public.press_me();
  sid uuid;
begin
  if me is null then raise exception 'not a member'; end if;
  if not exists (select 1 from public.profiles where id = me and kindle) then
    raise exception 'No Kindle is set up for you';
  end if;
  if not exists (
    select 1 from public.articles a
     where a.id = p_article_id and a.status = 'ready'
       and (not public.press_is_solo(me)
            or exists (select 1 from public.shares s where s.article_id = a.id and s.profile_id = me))
  ) then
    raise exception 'Nothing to send yet: the article has not been fetched';
  end if;

  select id into sid from public.kindle_sends
   where profile_id = me and article_id = p_article_id and status = 'pending'
   limit 1;
  if sid is not null then return sid; end if;

  if (select count(*) from public.kindle_sends
       where profile_id = me and requested_at > now() - interval '1 hour') >= 30 then
    raise exception 'Too many sends in the last hour';
  end if;

  insert into public.kindle_sends (article_id, profile_id) values (p_article_id, me)
  returning id into sid;
  return sid;
end $$;
revoke all on function public.press_send_to_kindle(uuid) from public, anon;
grant execute on function public.press_send_to_kindle(uuid) to authenticated;
