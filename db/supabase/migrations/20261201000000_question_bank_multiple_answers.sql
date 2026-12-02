alter table public.test_questions
  add column if not exists correct_answers jsonb;

alter table public.employee_portal_question_bank
  add column if not exists correct_answers jsonb;
