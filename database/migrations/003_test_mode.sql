-- PrintFlow: owner "Test mode" switch (no address / payment, orders go straight to the print queue).
-- Run once in Supabase -> SQL Editor. Safe to run again.
alter table public.shop_settings add column if not exists test_mode boolean not null default false;
