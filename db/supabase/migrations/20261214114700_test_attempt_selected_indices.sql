alter table public.test_attempts
  add column if not exists selected_option_indices jsonb;
