-- Explicit bootstrap for an empty schema. Store the endpoint and variable names, never credential values.
BEGIN;

UPDATE knowledge_platform.state
SET document = jsonb_set(
        document,
        '{connections}',
        jsonb_build_array(jsonb_build_object(
            'id', 'weknora',
            'provider', 'weknora',
            'tenant_id', (:'tenant_id')::text,
            'base_url', (:'base_url')::text,
            'read_api_key_env', 'WEKNORA_USER_KEY',
            'api_key_env', 'WEKNORA_ADMIN_KEY',
            'tenant_wide_access', true,
            'management_enabled', (:'management_enabled')::boolean
        ))
    ),
    revision = revision + 1
WHERE singleton = true
  AND revision = 0
  AND document = '{"authorization_mode":"tenant_roles","connections":[]}'::jsonb
  AND (:'tenant_id') ~ '^[1-9][0-9]{0,19}$'
  AND (:'base_url') ~ '^https?://[^[:space:]@/?#]+/?$'
  AND strpos((:'base_url'), chr(92)) = 0;

COMMIT;
