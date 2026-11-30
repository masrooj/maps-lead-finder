-- Mark which ladder follow-up was confirm-sent (+3 / +7)
ALTER TABLE businesses ADD COLUMN IF NOT EXISTS follow_up_3_sent BOOLEAN DEFAULT FALSE;
ALTER TABLE businesses ADD COLUMN IF NOT EXISTS follow_up_7_sent BOOLEAN DEFAULT FALSE;
