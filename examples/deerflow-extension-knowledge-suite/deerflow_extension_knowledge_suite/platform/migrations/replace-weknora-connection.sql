-- Run in the same transaction as schema initialization and any optional grants.
-- psql supplies validated, quoted values. Actual WeKnora keys never enter SQL.
SET LOCAL knowledge_suite.tenant_id TO :'tenant_id';
SET LOCAL knowledge_suite.base_url TO :'base_url';

DO $refresh_weknora$
DECLARE
    target_tenant text := current_setting('knowledge_suite.tenant_id');
    target_url text := current_setting('knowledge_suite.base_url');
    unsupported CONSTANT text := 'Replacement requires an empty tenant-role policy or a single WeKnora connection created by the installer.';
    old_document jsonb;
    old_policy jsonb;
    old_defaults jsonb;
    old_connections jsonb;
    old_connection jsonb;
    new_connection jsonb;
    new_document jsonb;
    managed boolean := false;
BEGIN
    SELECT document INTO STRICT old_document
    FROM knowledge_platform.state
    WHERE singleton
    FOR UPDATE;

    old_connections := old_document->'connections';
    old_policy := COALESCE(old_document->'policy', '{}'::jsonb);
    old_defaults := COALESCE(old_policy->'defaults', '{}'::jsonb);
    IF old_document->>'authorization_mode' IS DISTINCT FROM 'tenant_roles'
        OR jsonb_typeof(old_connections) IS DISTINCT FROM 'array'
        OR jsonb_typeof(old_policy) <> 'object'
        OR jsonb_typeof(old_defaults) <> 'object' THEN
        RAISE EXCEPTION '%', unsupported;
    END IF;
    IF jsonb_array_length(old_connections) > 1
        OR old_document - ARRAY['authorization_mode', 'connections', 'policy', 'grants'] <> '{}'::jsonb
        OR COALESCE(old_document->'grants', '[]'::jsonb) <> '[]'::jsonb
        OR old_policy - ARRAY['connections', 'spaces', 'defaults'] <> '{}'::jsonb
        OR COALESCE(old_policy->'connections', '{}'::jsonb) <> '{}'::jsonb
        OR COALESCE(old_policy->'spaces', '{}'::jsonb) <> '{}'::jsonb
        OR old_defaults - 'enabled' <> '{}'::jsonb
        OR jsonb_typeof(COALESCE(old_defaults->'enabled', 'true'::jsonb)) <> 'boolean' THEN
        RAISE EXCEPTION '%', unsupported;
    END IF;

    old_connection := old_connections->0;
    IF old_connection IS NOT NULL THEN
        IF jsonb_typeof(old_connection) IS DISTINCT FROM 'object' THEN
            RAISE EXCEPTION '%', unsupported;
        END IF;
        IF NOT (old_connection @> '{"id":"weknora","provider":"weknora","tenant_wide_access":true}'::jsonb)
            OR old_connection - ARRAY['id', 'provider', 'tenant_wide_access', 'base_url', 'tenant_id',
                                     'read_api_key_env', 'api_key_env', 'management_enabled', 'resources'] <> '{}'::jsonb
            OR jsonb_typeof(old_connection->'base_url') IS DISTINCT FROM 'string'
            OR jsonb_typeof(old_connection->'tenant_id') IS DISTINCT FROM 'string'
            OR old_connection->>'tenant_id' !~ '^[1-9][0-9]{0,19}$'
            OR jsonb_typeof(old_connection->'read_api_key_env') IS DISTINCT FROM 'string'
            OR old_connection->>'read_api_key_env' !~ '^[A-Za-z_][A-Za-z0-9_]*$'
            OR jsonb_typeof(old_connection->'api_key_env') IS DISTINCT FROM 'string'
            OR old_connection->>'api_key_env' !~ '^[A-Za-z_][A-Za-z0-9_]*$'
            OR jsonb_typeof(COALESCE(old_connection->'management_enabled', 'false'::jsonb)) <> 'boolean'
            OR COALESCE(old_connection->'resources', '[]'::jsonb) <> '[]'::jsonb
            OR (old_connection @> '{"management_enabled":true}'::jsonb
                AND old_connection->>'read_api_key_env' = old_connection->>'api_key_env') THEN
            RAISE EXCEPTION '%', unsupported;
        END IF;
    END IF;

    IF old_connection->>'tenant_id' = target_tenant
        AND regexp_replace(old_connection->>'base_url', '/$', '') = regexp_replace(target_url, '/$', '') THEN
        -- A trailing slash alone does not change the destination. Do not carry
        -- management to a different endpoint, tenant or credential reference.
        target_url := old_connection->>'base_url';
        managed := old_connection @> '{"management_enabled":true,"read_api_key_env":"WEKNORA_USER_KEY","api_key_env":"WEKNORA_ADMIN_KEY"}'::jsonb;
    END IF;

    new_connection := jsonb_build_object(
        'id', 'weknora',
        'provider', 'weknora',
        'tenant_id', target_tenant,
        'base_url', target_url,
        'read_api_key_env', 'WEKNORA_USER_KEY',
        'api_key_env', 'WEKNORA_ADMIN_KEY',
        'tenant_wide_access', true,
        'management_enabled', managed
    );
    IF old_connection ? 'resources' THEN
        new_connection := new_connection || '{"resources":[]}'::jsonb;
    END IF;
    new_document := jsonb_set(old_document, '{connections}', jsonb_build_array(new_connection));

    IF new_document IS DISTINCT FROM old_document THEN
        UPDATE knowledge_platform.state
        SET document = new_document, revision = revision + 1
        WHERE singleton;
        RAISE NOTICE 'WeKnora connection updated.';
    ELSE
        RAISE NOTICE 'WeKnora connection unchanged.';
    END IF;
END
$refresh_weknora$;
