IF COL_LENGTH(N'dbo.test_questions', N'correct_answers') IS NULL
  ALTER TABLE dbo.test_questions ADD correct_answers NVARCHAR(MAX) NULL;

IF COL_LENGTH(N'dbo.employee_portal_question_bank', N'correct_answers') IS NULL
  ALTER TABLE dbo.employee_portal_question_bank ADD correct_answers NVARCHAR(MAX) NULL;
