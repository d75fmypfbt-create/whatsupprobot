-- whatsupp: database changes for the event robot
-- Paste into Supabase → SQL Editor → New query, then press Run. Run once,
-- AFTER supabase-setup.sql and supabase-photos.sql.

-- 1. Listings remember where they came from.
alter table public.listings add column if not exists source     text;   -- e.g. 'iabilet', null = venue form
alter table public.listings add column if not exists source_key text;   -- same event from 2 sites = same key
alter table public.listings add column if not exists last_seen  date;   -- last day the robot still found it
create unique index if not exists listings_source_key_idx on public.listings (source_key);

-- 2. Events found by the robot go live straight away. Venue-form listings still wait for you.
--    (If you set a robot listing to 'rejected', the robot never changes it back.)
create or replace function public.robot_autoapprove() returns trigger
language plpgsql as $$
begin
  if new.source is not null and new.source <> 'form' then
    new.status := 'approved';
  end if;
  return new;
end $$;
drop trigger if exists robot_autoapprove on public.listings;
create trigger robot_autoapprove before insert on public.listings
  for each row execute function public.robot_autoapprove();

-- The venue form must not be able to pretend to be the robot.
-- Supabase gives the public full table rights by default, so take them away and give back only
-- the columns the form needs. Update and delete stay off for the public.
revoke insert, update, delete, truncate on public.listings from anon, authenticated;
grant insert (type, title, place, tag, when_label, start_date, end_date,
              lat, lng, town, url, photo_url, contact_name, contact_phone)
  on public.listings to anon, authenticated;
drop policy if exists "submit pending" on public.listings;
create policy "submit pending" on public.listings
  for insert to anon, authenticated
  with check (status = 'pending' and source is null);

-- 3. The robot's private address book of venues → map position (only the robot can read it).
create table if not exists public.venues (
  name_key   text primary key,
  name       text not null,
  lat        double precision,
  lng        double precision,
  town       text,
  updated_at timestamptz not null default now()
);
alter table public.venues enable row level security;   -- no policies = invisible to the app and the form
revoke all on public.venues from anon, authenticated;
