ALTER TABLE public.test_questions
  ADD COLUMN IF NOT EXISTS correct_answers JSONB;

ALTER TABLE public.employee_portal_question_bank
  ADD COLUMN IF NOT EXISTS correct_answers JSONB;
