# Privacy requests (delete / download my data)

The privacy page promises deletion confirmed within **7 days** of an email to privacy@thesopbot.com.
Make sure that mailbox exists and someone checks it.

## Website free trial (Supabase)
1. Find the person: Supabase -> Table Editor -> `trial_users`, search by email.
2. Download: copy their row and their rows in `trial_sops` (the `sop` and `transcript` columns).
3. Delete: `delete from public.trial_users where email = 'person@example.com';`
   This also deletes their SOPs (`trial_sops` rows cascade).
4. Reply to confirm deletion.

## Phone line customers
Delete or ask them to confirm which of these exist: Supabase `clients` and `calls_log` rows, Airtable Calls Log /
Clients rows, their Google Drive company folder and SOP docs, the call recording in Vapi (Calls -> the call -> delete).
