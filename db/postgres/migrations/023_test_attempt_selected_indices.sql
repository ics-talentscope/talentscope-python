ALTER TABLE test_attempts
  ADD COLUMN IF NOT EXISTS selected_option_indices JSONB NULL;
