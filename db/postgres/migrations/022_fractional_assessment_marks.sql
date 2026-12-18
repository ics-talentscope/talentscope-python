ALTER TABLE tests
  ALTER COLUMN correct_marks TYPE NUMERIC(10,2)
  USING correct_marks::NUMERIC(10,2);
