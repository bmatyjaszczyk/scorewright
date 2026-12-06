-- Every timestamp is ISO 8601 UTC text. Money is integer pence.

CREATE TABLE batches (
    batch_id        TEXT PRIMARY KEY,
    source          TEXT NOT NULL,
    content_sha256  TEXT NOT NULL,
    received_at     TEXT NOT NULL,
    report          TEXT NOT NULL  -- JSON: what was stored and what was skipped
);

CREATE TABLE products (
    id                  TEXT PRIMARY KEY,
    name                TEXT NOT NULL,
    brand               TEXT NOT NULL,
    category            TEXT NOT NULL,
    vertical            TEXT NOT NULL,
    units_per_pack      INTEGER CHECK (units_per_pack > 0),
    units_per_day       REAL CHECK (units_per_day > 0),
    certifications      TEXT NOT NULL DEFAULT '[]',  -- JSON list of strings
    third_party_tested  INTEGER NOT NULL DEFAULT 0 CHECK (third_party_tested IN (0, 1)),
    for_children        INTEGER NOT NULL DEFAULT 0 CHECK (for_children IN (0, 1)),
    ingredients         TEXT,  -- JSON list; NULL means no confirmed label
    batch_id            TEXT NOT NULL REFERENCES batches (batch_id),
    submitted_at        TEXT NOT NULL,  -- of the batch that last changed it: older ones lose
    updated_at          TEXT NOT NULL
);
CREATE INDEX products_category ON products (category);

CREATE TABLE reviews (
    id                INTEGER PRIMARY KEY,
    product_id        TEXT NOT NULL REFERENCES products (id),
    source            TEXT NOT NULL,
    source_review_id  TEXT NOT NULL,
    stars             REAL NOT NULL CHECK (stars BETWEEN 1 AND 5),
    efficacy          INTEGER CHECK (efficacy IN (-1, 0, 1)),
    side_effect       TEXT CHECK (side_effect IN ('none', 'mild', 'serious')),
    body              TEXT NOT NULL DEFAULT '',
    batch_id          TEXT NOT NULL REFERENCES batches (batch_id),
    UNIQUE (source, source_review_id)
);
CREATE INDEX reviews_product ON reviews (product_id);

-- Append-only: a row is written once by intake and decided once by the price ledger.
CREATE TABLE price_observations (
    id            INTEGER PRIMARY KEY,
    product_id    TEXT NOT NULL REFERENCES products (id),
    seller        TEXT NOT NULL,
    observed_at   TEXT NOT NULL,
    price_pence   INTEGER CHECK (price_pence > 0),
    in_stock      INTEGER NOT NULL CHECK (in_stock IN (0, 1)),
    batch_id      TEXT NOT NULL REFERENCES batches (batch_id),
    decision      TEXT CHECK (decision IN
                    ('accepted', 'confirmed', 'held', 'out_of_stock', 'stale')),
    reason        TEXT,
    large_change  INTEGER NOT NULL DEFAULT 0 CHECK (large_change IN (0, 1)),
    decided_at    TEXT,
    decision_seq  INTEGER UNIQUE,  -- the order decisions were made in, for replay
    UNIQUE (product_id, seller, observed_at)
);
CREATE INDEX price_observations_undecided ON price_observations (observed_at, id)
    WHERE decision IS NULL;

CREATE TABLE current_prices (
    product_id      TEXT NOT NULL REFERENCES products (id),
    seller          TEXT NOT NULL,
    price_pence     INTEGER CHECK (price_pence > 0),
    in_stock        INTEGER NOT NULL CHECK (in_stock IN (0, 1)),
    observed_at     TEXT NOT NULL,
    observation_id  INTEGER NOT NULL REFERENCES price_observations (id),
    PRIMARY KEY (product_id, seller)
);

CREATE TABLE pending_swings (
    product_id   TEXT NOT NULL REFERENCES products (id),
    seller       TEXT NOT NULL,
    price_pence  INTEGER NOT NULL CHECK (price_pence > 0),
    first_seen   TEXT NOT NULL,
    PRIMARY KEY (product_id, seller)
);

CREATE TABLE scores (
    product_id        TEXT PRIMARY KEY REFERENCES products (id),
    overall           REAL CHECK (overall BETWEEN 0 AND 100),
    components        TEXT NOT NULL,  -- JSON
    breakdown         TEXT NOT NULL,  -- JSON
    missing_required  TEXT NOT NULL,  -- JSON list
    profile_version   INTEGER NOT NULL,
    inputs_sha256     TEXT NOT NULL,
    computed_at       TEXT NOT NULL
);

CREATE TABLE summaries (
    product_id     TEXT PRIMARY KEY REFERENCES products (id),
    inputs_sha256  TEXT NOT NULL,  -- the facts the text was written from
    status         TEXT NOT NULL CHECK (status IN ('approved', 'rejected')),
    summary        TEXT NOT NULL,
    pros           TEXT NOT NULL,  -- JSON list
    cons           TEXT NOT NULL,  -- JSON list
    best_for       TEXT NOT NULL,
    issues         TEXT NOT NULL,  -- JSON list: why the quality gate rejected it
    model          TEXT NOT NULL,
    created_at     TEXT NOT NULL
);
