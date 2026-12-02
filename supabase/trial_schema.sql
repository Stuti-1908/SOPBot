-- Free website trial (payments/app/trial). Run once in the Supabase SQL Editor.
-- Only the payments backend (service key) touches these tables; RLS with no
-- policies blocks the public anon key entirely.

create table if not exists public.trial_users (
    id uuid primary key default gen_random_uuid(),
    email text unique not null,
    name text not null,
    company text not null,
    phone text not null default '',
    sms_consent_at timestamptz,
    email_domain text not null,
    verify_token_hash text unique,
    verify_sent_at timestamptz,
    session_token_hash text unique,
    verified_at timestamptz,
    sops_used integer not null default 0,
    chat_day date,
    chat_calls integer not null default 0,
    created_at timestamptz not null default now()
);
create index if not exists trial_users_email_domain_idx on public.trial_users (email_domain);
create index if not exists trial_users_created_at_idx on public.trial_users (created_at);

create table if not exists public.trial_sops (
    id uuid primary key default gen_random_uuid(),
    trial_user_id uuid not null references public.trial_users(id) on delete cascade,
    process_name text not null default '',
    sop jsonb not null,
    transcript text not null default '',
    input_tokens integer,
    output_tokens integer,
    created_at timestamptz not null default now()
);
create index if not exists trial_sops_user_idx on public.trial_sops (trial_user_id, created_at desc);

alter table public.trial_users enable row level security;
alter table public.trial_sops enable row level security;

notify pgrst, 'reload schema';
