-- Track per-field source URLs and distinguish field fills from real changes.

ALTER TABLE entities
    ADD COLUMN IF NOT EXISTS field_sources jsonb NOT NULL DEFAULT '{}'::jsonb;

ALTER TABLE entity_changes
    ADD COLUMN IF NOT EXISTS kind text NOT NULL DEFAULT 'change';

UPDATE entity_changes SET kind = 'fill' WHERE old IS NULL;

CREATE INDEX IF NOT EXISTS entity_changes_kind_observed_idx
    ON entity_changes (kind, observed_at DESC);
