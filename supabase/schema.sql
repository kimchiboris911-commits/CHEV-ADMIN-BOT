-- CHEV AUTOMATION booking bot schema
-- All business data is protected by RLS and a server-only API key.
create extension if not exists btree_gist with schema extensions;

create schema if not exists private;
revoke all on schema private from public, anon, authenticated;
grant usage on schema private to anon;

create table private.bot_api_secrets (
  name text primary key,
  key_hash text not null,
  created_at timestamptz not null default now()
);
revoke all on table private.bot_api_secrets from public, anon, authenticated;

insert into private.bot_api_secrets (name, key_hash)
values ('chev_bot', '20a3a5386d2d65c863d7601c79c2fb5d96b182287fc2d8a42f9f622fa65b79d2');

create or replace function private.chev_api_key_ok()
returns boolean
language sql
stable
security definer
set search_path = ''
as $$
  select exists (
    select 1
    from private.bot_api_secrets as s
    where s.name = 'chev_bot'
      and s.key_hash = pg_catalog.encode(
        extensions.digest(
          pg_catalog.convert_to(
            coalesce(
              pg_catalog.current_setting('request.headers', true)::jsonb ->> 'x-chev-api-key',
              ''
            ),
            'UTF8'
          ),
          'sha256'
        ),
        'hex'
      )
  );
$$;

revoke all on function private.chev_api_key_ok() from public;
grant execute on function private.chev_api_key_ok() to anon;

create table public.businesses (
  id uuid primary key default gen_random_uuid(),
  name text not null check (char_length(name) between 2 and 100),
  slug text not null unique check (slug ~ '^[A-Za-z0-9_-]{6,32}$'),
  timezone text not null default 'Europe/Amsterdam',
  open_days integer[] not null default array[0,1,2,3,4]::integer[],
  open_time time not null default '09:00',
  close_time time not null default '18:00',
  slot_interval_minutes integer not null default 30 check (slot_interval_minutes between 5 and 120),
  days_ahead integer not null default 21 check (days_ahead between 1 and 60),
  currency text not null default 'EUR' check (currency ~ '^[A-Z]{3}
  owner_connect_token text unique,
  owner_connected_at timestamptz,
  created_by_telegram_id bigint not null,
  is_active boolean not null default true,
  created_at timestamptz not null default now(),
  check (open_time < close_time),
  check (cardinality(open_days) between 1 and 7)
);

create index businesses_owner_chat_id_idx on public.businesses(owner_chat_id);
create index businesses_created_at_idx on public.businesses(created_at desc);

create table public.services (
  id uuid primary key default gen_random_uuid(),
  business_id uuid not null references public.businesses(id) on delete cascade,
  name text not null check (char_length(name) between 1 and 100),
  duration_minutes integer not null check (duration_minutes between 5 and 480),
  price text not null default '',
  is_active boolean not null default true,
  sort_order integer not null default 0,
  created_at timestamptz not null default now()
);

create index services_business_active_idx on public.services(business_id, is_active, sort_order);

create table public.bookings (
  id uuid primary key default gen_random_uuid(),
  business_id uuid not null references public.businesses(id) on delete cascade,
  service_id uuid references public.services(id) on delete set null,
  service_name text not null,
  service_price text not null default '',
  customer_chat_id bigint not null,
  customer_name text not null check (char_length(customer_name) between 2 and 80),
  customer_phone text not null,
  booking_date date not null,
  booking_time time not null,
  duration_minutes integer not null check (duration_minutes between 5 and 480),
  status text not null default 'confirmed' check (status in ('pending', 'confirmed', 'cancelled')),
  created_at timestamptz not null default now(),
  booking_period tsrange generated always as (
    tsrange(
      booking_date + booking_time,
      booking_date + booking_time + (duration_minutes * interval '1 minute'),
      '[)'
    )
  ) stored
);

alter table public.bookings
  add constraint bookings_no_overlapping_active
  exclude using gist (
    business_id with =,
    booking_period with &&
  )
  where (status in ('pending', 'confirmed'));

create index bookings_business_date_idx on public.bookings(business_id, booking_date, booking_time);
create index bookings_customer_idx on public.bookings(customer_chat_id);

create table public.bot_sessions (
  telegram_user_id bigint primary key,
  chat_id bigint not null,
  state text not null,
  data jsonb not null default '{}'::jsonb,
  updated_at timestamptz not null default now()
);

create index bot_sessions_updated_at_idx on public.bot_sessions(updated_at);

-- Every exposed table has RLS. Only the server holding CHEV_DB_API_KEY can use it.
do $$
declare
  table_name text;
begin
  foreach table_name in array array['businesses', 'services', 'bookings', 'bot_sessions']
  loop
    execute format('alter table public.%I enable row level security', table_name);
    execute format('alter table public.%I force row level security', table_name);
    execute format(
      'create policy chev_bot_server_only on public.%I for all to anon using (private.chev_api_key_ok()) with check (private.chev_api_key_ok())',
      table_name
    );
    execute format('revoke all on table public.%I from public, authenticated', table_name);
    execute format('grant select, insert, update, delete on table public.%I to anon', table_name);
  end loop;
end
$$;

grant usage on schema public to anon;
),
  greeting_photo_file_id text,
  greeting_text text not null default 'Здравствуйте! Это онлайн-запись в {business_name}.',
  owner_chat_id bigint,
  owner_connect_token text unique,
  owner_connected_at timestamptz,
  owner_username text,
  owner_connected_username text,
  scenario_type text not null default 'business' check (scenario_type in ('blogger_expert','business','specialist','custom')),
  created_by_telegram_id bigint not null,
  is_active boolean not null default true,
  created_at timestamptz not null default now(),
  check (open_time < close_time),
  check (cardinality(open_days) between 1 and 7)
);

create index businesses_owner_chat_id_idx on public.businesses(owner_chat_id);
create index businesses_created_at_idx on public.businesses(created_at desc);

create table public.services (
  id uuid primary key default gen_random_uuid(),
  business_id uuid not null references public.businesses(id) on delete cascade,
  name text not null check (char_length(name) between 1 and 100),
  duration_minutes integer not null check (duration_minutes between 5 and 480),
  price text not null default '',
  is_active boolean not null default true,
  sort_order integer not null default 0,
  created_at timestamptz not null default now()
);

create index services_business_active_idx on public.services(business_id, is_active, sort_order);

create table public.bookings (
  id uuid primary key default gen_random_uuid(),
  business_id uuid not null references public.businesses(id) on delete cascade,
  service_id uuid references public.services(id) on delete set null,
  service_name text not null,
  service_price text not null default '',
  customer_chat_id bigint not null,
  customer_name text not null check (char_length(customer_name) between 2 and 80),
  customer_phone text not null,
  booking_date date not null,
  booking_time time not null,
  duration_minutes integer not null check (duration_minutes between 5 and 480),
  status text not null default 'confirmed' check (status in ('pending', 'confirmed', 'cancelled')),
  created_at timestamptz not null default now(),
  booking_period tsrange generated always as (
    tsrange(
      booking_date + booking_time,
      booking_date + booking_time + (duration_minutes * interval '1 minute'),
      '[)'
    )
  ) stored
);

alter table public.bookings
  add constraint bookings_no_overlapping_active
  exclude using gist (
    business_id with =,
    booking_period with &&
  )
  where (status in ('pending', 'confirmed'));

create index bookings_business_date_idx on public.bookings(business_id, booking_date, booking_time);
create index bookings_customer_idx on public.bookings(customer_chat_id);

create table public.bot_sessions (
  telegram_user_id bigint primary key,
  chat_id bigint not null,
  state text not null,
  data jsonb not null default '{}'::jsonb,
  updated_at timestamptz not null default now()
);

create index bot_sessions_updated_at_idx on public.bot_sessions(updated_at);

-- Every exposed table has RLS. Only the server holding CHEV_DB_API_KEY can use it.
do $$
declare
  table_name text;
begin
  foreach table_name in array array['businesses', 'services', 'bookings', 'bot_sessions']
  loop
    execute format('alter table public.%I enable row level security', table_name);
    execute format('alter table public.%I force row level security', table_name);
    execute format(
      'create policy chev_bot_server_only on public.%I for all to anon using (private.chev_api_key_ok()) with check (private.chev_api_key_ok())',
      table_name
    );
    execute format('revoke all on table public.%I from public, authenticated', table_name);
    execute format('grant select, insert, update, delete on table public.%I to anon', table_name);
  end loop;
end
$$;

grant usage on schema public to anon;
