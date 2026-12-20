-- Job boards (Greenhouse / Lever / Ashby) Sift has seen, and whose they are.
CREATE TABLE ats_boards (
    kind          text NOT NULL,
    slug          text NOT NULL,          -- lowercased
    slug_original text NOT NULL,          -- as first seen in a URL (used for API calls)
    eu            boolean NOT NULL DEFAULT false,
    company       text,                   -- display name, e.g. "Helsing"
    company_key   text,                   -- company_key(company), for lookups
    first_seen    timestamptz NOT NULL DEFAULT now(),
    last_seen     timestamptz NOT NULL DEFAULT now(),
    last_fetched  timestamptz,
    last_job_count int,
    PRIMARY KEY (kind, slug)
);
CREATE INDEX ats_boards_company_key_idx ON ats_boards (company_key);
