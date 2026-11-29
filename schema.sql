-- Run this once in the Supabase SQL editor.
-- The Captify project already has a `subtitles` table. This file keeps a clean
-- local copy of the expected shape, ensures the public Storage bucket exists,
-- and adds the minimal policies needed by the frontend upload flow.

create extension if not exists pgcrypto;

-- Plan gate for studio styles and export watermarks.
alter table public.profiles add column if not exists plan text default 'free';

create table if not exists public.subtitles (
  id uuid primary key default gen_random_uuid(),
  project_id uuid references public.projects (id),
  style_preset text not null default 'hormozi',
  words jsonb not null,
  created_at timestamptz not null default now()
);

create index if not exists subtitles_created_at_idx
  on public.subtitles (created_at desc);

insert into storage.buckets (id, name, public)
values ('captify-videos', 'captify-videos', true)
on conflict (id) do nothing;

drop policy if exists "captify videos public read" on storage.objects;
create policy "captify videos public read"
  on storage.objects for select
  to public
  using (bucket_id = 'captify-videos');

-- Uploads are intentionally NOT granted to `anon`. The backend creates
-- service-role signed upload URLs, so the service key never reaches the browser.
