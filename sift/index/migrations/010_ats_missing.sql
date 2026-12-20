-- When a board's API last answered 404 (NULL = it works or was never fetched).
ALTER TABLE ats_boards ADD COLUMN IF NOT EXISTS missing_since timestamptz;
