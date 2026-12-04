-- M38 E2: faktury z poczty — sprzedawca, waluta ('' = nieznana), flaga „do sprawdzenia” i pozycje
-- (do gwarancji). Addytywna.
ALTER TABLE invoice ADD COLUMN seller TEXT;
ALTER TABLE invoice ADD COLUMN seller_nip TEXT;
ALTER TABLE invoice ADD COLUMN currency TEXT NOT NULL DEFAULT 'PLN';
ALTER TABLE invoice ADD COLUMN needs_review INTEGER NOT NULL DEFAULT 0;
CREATE TABLE IF NOT EXISTS invoice_item (
    invoice_id INTEGER NOT NULL REFERENCES invoice (id) ON DELETE CASCADE,
    position INTEGER NOT NULL,      -- kolejność z pliku
    name TEXT NOT NULL,
    amount TEXT NOT NULL,           -- Decimal jako tekst
    PRIMARY KEY (invoice_id, position)
);
