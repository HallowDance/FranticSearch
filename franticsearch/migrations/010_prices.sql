-- Card prices from Scryfall's bulk file (PLAN.md § Prices), kept apart from printings so the
-- daily price changes don't rewrite the printings' FTS entries. Missing = no price known.
CREATE TABLE prices (
    printing_id TEXT PRIMARY KEY REFERENCES printings(scryfall_id) ON DELETE CASCADE,
    eur         REAL,
    eur_foil    REAL,
    usd         REAL,
    usd_foil    REAL,
    usd_etched  REAL
);

-- Re-import the current Scryfall file on the next sync, so prices fill in right away.
DELETE FROM meta WHERE key = 'scryfall_updated_at';
