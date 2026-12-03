-- Reminder emails + free WorkflowIQ request for the website trial.
-- Run once in the Supabase SQL Editor (after trial_schema.sql).

alter table public.trial_users
    add column if not exists last_sop_at timestamptz,
    add column if not exists sop_reminders_sent integer not null default 0,
    add column if not exists wiq_reminders_sent integer not null default 0,
    add column if not exists last_reminder_at timestamptz,
    add column if not exists reminders_paused boolean not null default false,
    add column if not exists wiq_requested_at timestamptz;

notify pgrst, 'reload schema';
