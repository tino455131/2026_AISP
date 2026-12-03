-- v2: archives are permanent; memory eligibility and delivery deadlines are independent.
ALTER TABLE conversation_sessions RENAME COLUMN expires_at TO memory_expires_at;
ALTER TABLE conversation_messages RENAME COLUMN expires_at TO memory_expires_at;
ALTER TABLE conversation_messages ADD COLUMN deleted_at TEXT;
ALTER TABLE artifacts ADD COLUMN deleted_at TEXT;
ALTER TABLE artifacts ADD COLUMN invalidated_at TEXT;
ALTER TABLE artifacts ADD COLUMN invalidation_reason TEXT;
ALTER TABLE sources ADD COLUMN history_version INTEGER NOT NULL DEFAULT 1 CHECK(history_version > 0);
CREATE INDEX artifact_validity ON artifacts(invalidated_at,deleted_at);
CREATE INDEX resource_sources_by_source ON resource_sources(source_id,resource_id);
CREATE INDEX delivery_provider_lookup ON deliveries(team_id,provider_message_id);
