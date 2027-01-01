-- Additive RKO team CRM. Existing booking and legacy CHEV tables are left untouched.
create table if not exists public.rko_team_members (
  business_id uuid not null references public.businesses(id) on delete cascade,
  telegram_user_id bigint not null,
  display_name text not null,
  telegram_username text,
  role text not null default 'staff' check (role in ('owner', 'staff')),
  is_active boolean not null default true,
  invited_by bigint,
  created_at timestamptz not null default now(),
  primary key (business_id, telegram_user_id)
);
create index if not exists rko_team_members_user_idx on public.rko_team_members (telegram_user_id, is_active);

create table if not exists public.rko_settings (
  business_id uuid primary key references public.businesses(id) on delete cascade,
  goal_amount numeric(12,2) not null default 100000 check (goal_amount > 0),
  goal_days integer not null default 7 check (goal_days between 1 and 365),
  goal_started_at timestamptz not null default now(),
  monthly_working_share numeric(5,2) check (monthly_working_share is null or monthly_working_share between 0 and 100),
  quality_checked_at timestamptz,
  updated_at timestamptz not null default now()
);

create table if not exists public.rko_clients (
  id uuid primary key default gen_random_uuid(),
  business_id uuid not null references public.businesses(id) on delete cascade,
  customer_name text not null check (char_length(btrim(customer_name)) between 1 and 100),
  phone text,
  telegram_username text,
  product_type text not null check (product_type in ('ip_npd', 'ip_other', 'ooo')),
  status text not null default 'new' check (status in ('new','contacted','interested','application_submitted','registered','account_opened','activated','lost','rejected')),
  commission_amount numeric(12,2) not null default 3070 check (commission_amount >= 0),
  commission_status text not null default 'pending_activation' check (commission_status in ('pending_activation','hold','monthly_review','approved','declined')),
  assigned_to bigint not null,
  created_by bigint not null,
  source text,
  next_contact_at timestamptz,
  application_at timestamptz,
  account_opened_at timestamptz,
  activated_at timestamptz,
  funded_amount numeric(12,2) not null default 0 check (funded_amount >= 0),
  hold_until timestamptz,
  approved_at timestamptz,
  declined_at timestamptz,
  decline_reason text,
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now(),
  constraint rko_clients_assignee_fkey foreign key (business_id, assigned_to)
    references public.rko_team_members (business_id, telegram_user_id),
  constraint rko_clients_creator_fkey foreign key (business_id, created_by)
    references public.rko_team_members (business_id, telegram_user_id)
);
create index if not exists rko_clients_team_created_idx on public.rko_clients (business_id, created_at desc);
create index if not exists rko_clients_assignee_created_idx on public.rko_clients (business_id, assigned_to, created_at desc);
create index if not exists rko_clients_commission_idx on public.rko_clients (business_id, commission_status, hold_until);

create table if not exists public.rko_client_notes (
  id uuid primary key default gen_random_uuid(),
  business_id uuid not null references public.businesses(id) on delete cascade,
  client_id uuid not null references public.rko_clients(id) on delete cascade,
  author_id bigint not null,
  kind text not null default 'note' check (kind in ('note','call','message')),
  body text not null check (char_length(btrim(body)) between 1 and 2000),
  created_at timestamptz not null default now(),
  constraint rko_notes_author_fkey foreign key (business_id, author_id)
    references public.rko_team_members (business_id, telegram_user_id)
);
create index if not exists rko_client_notes_client_idx on public.rko_client_notes (business_id, client_id, created_at desc);

create table if not exists public.rko_status_history (
  id bigint generated always as identity primary key,
  business_id uuid not null references public.businesses(id) on delete cascade,
  client_id uuid not null references public.rko_clients(id) on delete cascade,
  changed_by bigint not null,
  old_status text,
  new_status text not null,
  created_at timestamptz not null default now(),
  constraint rko_history_author_fkey foreign key (business_id, changed_by)
    references public.rko_team_members (business_id, telegram_user_id)
);
create index if not exists rko_status_history_client_idx on public.rko_status_history (business_id, client_id, created_at desc);

create table if not exists public.rko_invites (
  id uuid primary key default gen_random_uuid(),
  business_id uuid not null references public.businesses(id) on delete cascade,
  token_hash text not null unique,
  role text not null default 'staff' check (role = 'staff'),
  created_by bigint not null,
  expires_at timestamptz not null,
  used_by bigint,
  used_at timestamptz,
  created_at timestamptz not null default now(),
  constraint rko_invites_creator_fkey foreign key (business_id, created_by)
    references public.rko_team_members (business_id, telegram_user_id)
);
create index if not exists rko_invites_business_idx on public.rko_invites (business_id, expires_at desc);

-- Bootstrap the existing RKO workspace: owner from the connected business profile;
-- other existing CHEV profiles are added as staff. Legacy records are not modified.
insert into public.rko_team_members (business_id, telegram_user_id, display_name, telegram_username, role)
select b.id, p.telegram_user_id, coalesce(nullif(btrim(p.display_name), ''), 'Сотрудник'),
       p.telegram_username,
       case when p.telegram_user_id = b.owner_chat_id then 'owner' else 'staff' end
from public.businesses b
cross join public.creator_profiles p
where b.name = 'Максим РКО'
on conflict (business_id, telegram_user_id) do nothing;

insert into public.rko_team_members (business_id, telegram_user_id, display_name, role)
select b.id, b.owner_chat_id, 'Владелец', 'owner'
from public.businesses b
where b.name = 'Максим РКО' and b.owner_chat_id is not null
  and not exists (select 1 from public.rko_team_members m
                  where m.business_id = b.id and m.telegram_user_id = b.owner_chat_id)
on conflict (business_id, telegram_user_id) do nothing;

insert into public.rko_settings (business_id, goal_amount, goal_days)
select id, 100000, 7 from public.businesses where name = 'Максим РКО'
on conflict (business_id) do nothing;

-- Every new table is server-only, protected by the existing CHEV_DB_API_KEY gate.
do $$
declare table_name text;
begin
  foreach table_name in array array['rko_team_members','rko_settings','rko_clients','rko_client_notes','rko_status_history','rko_invites']
  loop
    execute format('alter table public.%I enable row level security', table_name);
    execute format('alter table public.%I force row level security', table_name);
    execute format('drop policy if exists chev_bot_server_only on public.%I', table_name);
    execute format('create policy chev_bot_server_only on public.%I for all to anon using (private.chev_api_key_ok()) with check (private.chev_api_key_ok())', table_name);
    execute format('revoke all on table public.%I from public, authenticated', table_name);
    execute format('grant select, insert, update, delete on table public.%I to anon', table_name);
  end loop;
end
$$;
grant usage on schema public to anon;
grant usage, select on all sequences in schema public to anon;
