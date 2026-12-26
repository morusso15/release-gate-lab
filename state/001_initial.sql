CREATE TABLE ledger (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    target TEXT NOT NULL,
    installation_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    high_water INTEGER NOT NULL DEFAULT 0 CHECK (high_water >= 0)
);

CREATE TABLE attempts (
    request_id TEXT PRIMARY KEY,
    sequence INTEGER NOT NULL UNIQUE CHECK (sequence > 0),
    target TEXT NOT NULL,
    manifest_digest TEXT NOT NULL,
    expected_image_id TEXT NOT NULL,
    approval_sha256 TEXT NOT NULL,
    signer TEXT NOT NULL,
    stage TEXT NOT NULL CHECK (stage IN (
        'pending', 'verified', 'failed', 'needs_reconciliation', 'rejected'
    )),
    resolved INTEGER NOT NULL CHECK (resolved IN (0, 1)),
    consumed_at TEXT NOT NULL
);

CREATE UNIQUE INDEX one_unresolved ON attempts(resolved) WHERE resolved = 0;

CREATE TABLE events (
    id INTEGER PRIMARY KEY,
    timestamp TEXT NOT NULL,
    request_id TEXT,
    command TEXT NOT NULL,
    stage TEXT NOT NULL,
    receipt TEXT NOT NULL CHECK (json_valid(receipt))
);

PRAGMA user_version = 1;
