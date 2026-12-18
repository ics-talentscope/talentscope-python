IF COL_LENGTH(N'dbo.tests', N'correct_marks') IS NOT NULL
  ALTER TABLE dbo.tests ALTER COLUMN correct_marks DECIMAL(10,2) NULL;
