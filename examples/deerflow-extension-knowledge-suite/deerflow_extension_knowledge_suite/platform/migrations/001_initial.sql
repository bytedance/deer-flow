-- Apply using the extension schema owner. The runtime role needs no DDL rights.
CREATE SCHEMA IF NOT EXISTS knowledge_platform;
CREATE TABLE IF NOT EXISTS knowledge_platform.state (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    revision bigint NOT NULL DEFAULT 0 CHECK (revision >= 0),
    document jsonb NOT NULL CHECK (jsonb_typeof(document) = 'object')
);
INSERT INTO knowledge_platform.state (singleton, document)
VALUES (true, '{"authorization_mode":"tenant_roles","connections":[]}'::jsonb)
ON CONFLICT (singleton) DO NOTHING;
