IF COL_LENGTH(N'dbo.test_attempts', N'selected_option_indices') IS NULL
  ALTER TABLE dbo.test_attempts ADD selected_option_indices NVARCHAR(MAX) NULL;
