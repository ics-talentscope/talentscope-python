alter table public.tests
  alter column correct_marks type numeric(10,2)
  using correct_marks::numeric(10,2);
