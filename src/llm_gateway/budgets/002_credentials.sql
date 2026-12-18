CREATE TABLE gateway_api_keys (
    id uuid PRIMARY KEY,
    team text NOT NULL CHECK (length(btrim(team)) > 0),
    label text NOT NULL CHECK (length(btrim(label)) BETWEEN 1 AND 100),
    digest text NOT NULL UNIQUE CHECK (digest ~ '^[a-f0-9]{64}$'),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    expires_at timestamptz NOT NULL,
    revoked_at timestamptz,
    CHECK (expires_at > created_at)
);
CREATE INDEX gateway_api_keys_team ON gateway_api_keys(team, created_at);

CREATE TABLE gateway_key_audit (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    key_id uuid NOT NULL REFERENCES gateway_api_keys(id),
    action text NOT NULL CHECK (action IN ('issued', 'revoked')),
    actor text NOT NULL CHECK (length(btrim(actor)) > 0),
    reason text NOT NULL CHECK (length(btrim(reason)) > 0),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
