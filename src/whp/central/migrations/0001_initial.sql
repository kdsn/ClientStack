-- 0001_initial: customers, domains, servers, services, tasks and audit log.
-- Each migration runs in its own transaction (see whp.central.db.migrate).

CREATE TABLE admins (
    id            uuid PRIMARY KEY,
    username      text NOT NULL UNIQUE CHECK (username ~ '^[a-z][a-z0-9._-]{1,31}$'),
    password_hash text NOT NULL,
    created_at    timestamptz NOT NULL DEFAULT now()
);

-- One row; holds the hash of the one-time token for creating the first admin.
CREATE TABLE bootstrap (
    id          int PRIMARY KEY CHECK (id = 1),
    token_hash  text,
    created_at  timestamptz NOT NULL DEFAULT now(),
    used_at     timestamptz
);

CREATE TABLE customers (
    id          uuid PRIMARY KEY,
    handle      text NOT NULL UNIQUE CHECK (handle ~ '^[a-z][a-z0-9-]{1,30}[a-z0-9]$'),
    name        text NOT NULL,
    created_at  timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE domains (
    id          uuid PRIMARY KEY,
    customer_id uuid NOT NULL REFERENCES customers(id),
    name        text NOT NULL UNIQUE,
    created_at  timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE servers (
    id            uuid PRIMARY KEY,
    name          text NOT NULL UNIQUE,
    roles         text[] NOT NULL CHECK (roles <@ ARRAY['web','mail']::text[] AND cardinality(roles) > 0),
    status        text NOT NULL DEFAULT 'active' CHECK (status IN ('active','revoked')),
    hostname      text,
    agent_version text,
    enrolled_at   timestamptz NOT NULL DEFAULT now(),
    last_seen_at  timestamptz,
    revoked_at    timestamptz
);

CREATE TABLE enrollment_tokens (
    id          uuid PRIMARY KEY,
    token_hash  text NOT NULL UNIQUE,
    server_name text NOT NULL,
    roles       text[] NOT NULL CHECK (roles <@ ARRAY['web','mail']::text[] AND cardinality(roles) > 0),
    created_by  text NOT NULL,
    created_at  timestamptz NOT NULL DEFAULT now(),
    expires_at  timestamptz NOT NULL,
    used_at     timestamptz,
    server_id   uuid REFERENCES servers(id)
);

-- A server may hold up to two credentials while a rotation is in flight:
-- the current one and a pending one that becomes current on first use.
CREATE TABLE server_credentials (
    id           uuid PRIMARY KEY,
    server_id    uuid NOT NULL REFERENCES servers(id),
    secret_hash  text NOT NULL,
    state        text NOT NULL CHECK (state IN ('current','pending','revoked')),
    created_at   timestamptz NOT NULL DEFAULT now(),
    activated_at timestamptz,
    revoked_at   timestamptz
);
CREATE INDEX server_credentials_server ON server_credentials(server_id) WHERE state <> 'revoked';

-- Desired state. One row per provisioned resource; its id is the stable
-- resource id the agent uses (WordPress instance, mail domain, mailbox).
CREATE TABLE services (
    id               uuid PRIMARY KEY,
    kind             text NOT NULL CHECK (kind IN ('wordpress','maildomain','mailbox')),
    customer_id      uuid NOT NULL REFERENCES customers(id),
    domain_id        uuid NOT NULL REFERENCES domains(id),
    server_id        uuid NOT NULL REFERENCES servers(id),
    site_id          uuid,
    environment      text CHECK (environment IN ('production','staging')),
    hostname         text,
    local_part       text,
    parent_id        uuid REFERENCES services(id),
    spec             jsonb NOT NULL,
    desired_revision int NOT NULL DEFAULT 1,
    applied_revision int NOT NULL DEFAULT 0,
    status           text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','active','error')),
    last_error       text,
    created_at       timestamptz NOT NULL DEFAULT now(),
    updated_at       timestamptz NOT NULL DEFAULT now(),
    CHECK ((kind = 'wordpress') = (site_id IS NOT NULL AND environment IS NOT NULL AND hostname IS NOT NULL)),
    CHECK ((kind = 'mailbox') = (local_part IS NOT NULL AND parent_id IS NOT NULL))
);
CREATE UNIQUE INDEX services_wp_hostname ON services(hostname) WHERE kind = 'wordpress';
CREATE UNIQUE INDEX services_wp_site_env ON services(site_id, environment) WHERE kind = 'wordpress';
CREATE UNIQUE INDEX services_maildomain ON services(domain_id) WHERE kind = 'maildomain';
CREATE UNIQUE INDEX services_mailbox ON services(domain_id, local_part) WHERE kind = 'mailbox';

CREATE TABLE tasks (
    id               uuid PRIMARY KEY,
    service_id       uuid NOT NULL REFERENCES services(id),
    server_id        uuid NOT NULL REFERENCES servers(id),
    customer_id      uuid NOT NULL REFERENCES customers(id),
    type             text NOT NULL,
    type_version     int NOT NULL,
    config_revision  int NOT NULL,
    payload          jsonb NOT NULL,
    depends_on       uuid REFERENCES tasks(id),
    status           text NOT NULL DEFAULT 'pending'
                     CHECK (status IN ('pending','leased','succeeded','failed','superseded','rejected')),
    attempts         int NOT NULL DEFAULT 0,
    lease_expires_at timestamptz,
    last_error       text,
    result           jsonb,
    created_at       timestamptz NOT NULL DEFAULT now(),
    updated_at       timestamptz NOT NULL DEFAULT now(),
    completed_at     timestamptz,
    UNIQUE (service_id, config_revision)
);
CREATE INDEX tasks_deliverable ON tasks(server_id, created_at) WHERE status IN ('pending','leased');

CREATE TABLE audit_log (
    id      bigserial PRIMARY KEY,
    at      timestamptz NOT NULL DEFAULT now(),
    actor   text NOT NULL,
    action  text NOT NULL,
    target  text,
    result  text NOT NULL,
    detail  jsonb
);
CREATE INDEX audit_log_at ON audit_log(at);
