-- =============================================================================
-- Bootstrap schema-agnostic concerns. SQLAlchemy/Alembic owns table DDL
-- (Phase 2); here we only enable extensions and set DB-wide knobs.
-- =============================================================================

-- For fuzzy zone_id matching in /heatmap (e.g. "SKINCARE" vs "SKIN-CARE").
CREATE EXTENSION IF NOT EXISTS pg_trgm;

-- For UUID generation server-side (defence in depth — clients also send UUIDs).
CREATE EXTENSION IF NOT EXISTS "uuid-ossp";

-- Tighten default isolation; idempotent ingest relies on unique-violation
-- semantics, which work correctly at READ COMMITTED.
ALTER DATABASE storeintel SET default_transaction_isolation = 'read committed';
