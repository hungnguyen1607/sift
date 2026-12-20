-- One row per real-world entity returned by /v1/find.
CREATE TABLE entities (
    id bigserial PRIMARY KEY,
    type text NOT NULL,
    fields jsonb NOT NULL,
    confidence real NOT NULL,
    first_seen timestamptz NOT NULL DEFAULT now(),
    last_seen timestamptz NOT NULL DEFAULT now(),
    seen_count int NOT NULL DEFAULT 1,
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX entities_type_last_seen_idx ON entities (type, last_seen);
CREATE INDEX entities_lower_name_idx ON entities (lower(fields->>'name'));
CREATE INDEX entities_lower_title_idx ON entities (lower(fields->>'title'));

-- Every identity key pointing to an entity (e.g. profile URL and name+company).
CREATE TABLE entity_keys (
    type text NOT NULL,
    key text NOT NULL,
    entity_id bigint NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
    PRIMARY KEY (type, key)
);

CREATE INDEX entity_keys_entity_id_idx ON entity_keys (entity_id);

-- Where and when each entity was observed.
CREATE TABLE entity_sources (
    entity_id bigint NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
    url text NOT NULL,
    first_seen timestamptz NOT NULL DEFAULT now(),
    last_seen timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (entity_id, url)
);

-- Field-level change log for buying signals.
CREATE TABLE entity_changes (
    id bigserial PRIMARY KEY,
    entity_id bigint NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
    field text NOT NULL,
    old jsonb,
    new jsonb NOT NULL,
    source text,
    evidence text,
    observed_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX entity_changes_entity_observed_idx ON entity_changes (entity_id, observed_at);

-- Forgotten entities that must not be stored again.
CREATE TABLE entity_suppressions (
    type text NOT NULL,
    key text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (type, key)
);
