-- Run after deploying the service-role contact form and before enabling Turnstile.
begin;

alter table public.contact_messages add column if not exists turnstile_token_hash text;
create unique index if not exists contact_messages_turnstile_token_hash_idx
    on public.contact_messages (turnstile_token_hash) where turnstile_token_hash is not null;

revoke insert on table public.contact_messages from public, anon, authenticated;
grant insert on table public.contact_messages to service_role;

commit;
