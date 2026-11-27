CREATE TABLE gateway_budget_accounts (
    team text NOT NULL,
    period_start date NOT NULL,
    token_limit bigint NOT NULL CHECK (token_limit > 0),
    reserved_tokens bigint NOT NULL DEFAULT 0 CHECK (reserved_tokens >= 0),
    consumed_tokens bigint NOT NULL DEFAULT 0 CHECK (consumed_tokens >= 0),
    PRIMARY KEY (team, period_start)
);

CREATE TABLE gateway_budget_reservations (
    id uuid PRIMARY KEY,
    team text NOT NULL,
    period_start date NOT NULL,
    estimated_tokens bigint NOT NULL CHECK (estimated_tokens > 0),
    actual_tokens bigint CHECK (actual_tokens >= 0),
    state text NOT NULL DEFAULT 'reserved'
        CHECK (state IN ('reserved', 'dispatched', 'uncertain', 'settled')),
    provider text NOT NULL,
    model text NOT NULL,
    reason text,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    FOREIGN KEY (team, period_start) REFERENCES gateway_budget_accounts(team, period_start),
    CHECK ((state = 'settled') = (actual_tokens IS NOT NULL))
);
CREATE INDEX gateway_budget_pending ON gateway_budget_reservations(team, created_at)
    WHERE state <> 'settled';

CREATE TABLE gateway_budget_audit (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    reservation_id uuid NOT NULL REFERENCES gateway_budget_reservations(id),
    action text NOT NULL,
    actor text NOT NULL,
    evidence text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
