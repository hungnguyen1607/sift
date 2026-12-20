-- Track parser version on entities so parser-fix updates log as 'correction' instead of 'change'.

ALTER TABLE entities
    ADD COLUMN IF NOT EXISTS parser_version int NOT NULL DEFAULT 1;
