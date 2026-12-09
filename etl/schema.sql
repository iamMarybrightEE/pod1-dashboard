-- KinesisIQ events table, SQLite translation of the Postgres schema.
-- Column names, nullability and meaning are identical to the Postgres original
-- so rows can be moved into the production KinesisIQ database unchanged.
--
-- Type translation:
--   UUID         -> TEXT (canonical 36-char UUID string)
--   TIMESTAMPTZ  -> TEXT (ISO-8601 UTC, e.g. 2026-03-01T05:00:00Z)
--   JSONB        -> TEXT (validated with json_valid)
--   TEXT[]       -> TEXT (JSON array, e.g. ["analytics","research"])

CREATE TABLE IF NOT EXISTS events (
    event_id        TEXT PRIMARY KEY,
    source          TEXT NOT NULL,
    anon_id         TEXT NOT NULL,
    site_id         TEXT NOT NULL,
    zone            TEXT,
    event_time      TEXT NOT NULL,
    modality        TEXT NOT NULL,
    text_input      TEXT,
    payload         TEXT CHECK (payload IS NULL OR json_valid(payload)),
    consent_method  TEXT NOT NULL,
    consent_scope   TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(consent_scope)),
    privacy_token   TEXT NOT NULL,
    ingested_at     TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    geo_json        TEXT CHECK (geo_json IS NULL OR json_valid(geo_json))
);

CREATE INDEX IF NOT EXISTS idx_events_source      ON events(source);
CREATE INDEX IF NOT EXISTS idx_events_modality    ON events(modality);
CREATE INDEX IF NOT EXISTS idx_events_site_id     ON events(site_id);
CREATE INDEX IF NOT EXISTS idx_events_event_time  ON events(event_time);
CREATE INDEX IF NOT EXISTS idx_events_ingested_at ON events(ingested_at);
-- Composite indexes for measure windows (place + time within one source). Added for the
-- dashboard API, which evaluates a measure for every ward or neighbourhood at once.
CREATE INDEX IF NOT EXISTS idx_events_src_zone_time ON events(source, zone, event_time);
CREATE INDEX IF NOT EXISTS idx_events_src_site_time ON events(source, site_id, event_time);
CREATE INDEX IF NOT EXISTS idx_events_src_time      ON events(source, event_time);

-- Resolver keys inside geo_json. Partial so rows without that key are omitted.
-- (Postgres also has a GIN index on payload; SQLite has no equivalent.)
CREATE INDEX IF NOT EXISTS idx_events_geo_street
    ON events (json_extract(geo_json, '$.street'))
    WHERE json_extract(geo_json, '$.street') IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_events_geo_postal_prefix
    ON events (json_extract(geo_json, '$.postal_prefix'))
    WHERE json_extract(geo_json, '$.postal_prefix') IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_events_geo_neighbourhood_code
    ON events (json_extract(geo_json, '$.neighbourhood_code'))
    WHERE json_extract(geo_json, '$.neighbourhood_code') IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_events_geo_ward_code
    ON events (json_extract(geo_json, '$.ward_code'))
    WHERE json_extract(geo_json, '$.ward_code') IS NOT NULL;
