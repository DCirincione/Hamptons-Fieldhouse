begin;

create table if not exists public.mailing_unsubscribes (
    recipient_hash text primary key,
    created_at timestamptz not null default now()
);

create or replace view public.mailing_contacts with (security_invoker = true) as
with signup_emails as (
    select lower(btrim(email)) as email, concat_ws(' ', first_name, last_name) as name, created_at
    from public.bookings
    union all
    select lower(btrim(guardian_email)), guardian_name, created_at
    from public.camp_registrations
), latest as (
    select distinct on (email) email, name
    from signup_emails
    where email ~ '^[^[:space:]@]+@[^[:space:]@]+\.[^[:space:]@]+$'
    order by email, created_at desc nulls last, name
)
select latest.email, latest.name, opt_out.recipient_hash is not null as unsubscribed
from latest
left join public.mailing_unsubscribes as opt_out
    on opt_out.recipient_hash = encode(sha256(convert_to(latest.email, 'UTF8')), 'hex');

create table if not exists public.mailing_campaigns (
    id uuid primary key,
    audience text not null check (audience in ('all', 'selected')),
    subject text not null,
    message text not null,
    recipients text[] not null check (cardinality(recipients) > 0),
    created_at timestamptz not null default now()
);

create table if not exists public.mailing_deliveries (
    campaign_id uuid not null references public.mailing_campaigns(id),
    recipient_index integer not null check (recipient_index >= 0),
    status text not null check (status in ('sending', 'accepted', 'skipped', 'rejected')),
    primary key (campaign_id, recipient_index)
);

alter table public.mailing_unsubscribes enable row level security;
alter table public.mailing_campaigns enable row level security;
alter table public.mailing_deliveries enable row level security;
revoke all on public.mailing_contacts, public.mailing_unsubscribes, public.mailing_campaigns, public.mailing_deliveries
    from public, anon, authenticated;
grant select on public.mailing_contacts to service_role;
grant select, insert on public.mailing_unsubscribes, public.mailing_campaigns to service_role;
grant select, insert, update, delete on public.mailing_deliveries to service_role;

commit;
