-- M40 E1: gwarancje z faktur i oczekiwane zwroty. Kwoty jako tekst Decimal, daty ISO. Addytywna.
CREATE TABLE IF NOT EXISTS warranty (
    id INTEGER PRIMARY KEY,
    txn_id INTEGER NOT NULL REFERENCES txn (id) ON DELETE CASCADE,
    invoice_id INTEGER NOT NULL REFERENCES invoice (id) ON DELETE CASCADE,
    position INTEGER NOT NULL,      -- pozycja z `invoice_item`; -1 = cała faktura
    item TEXT NOT NULL,
    amount TEXT NOT NULL,
    bought_on TEXT,
    months INTEGER NOT NULL DEFAULT 24,
    ends_on TEXT,
    status TEXT NOT NULL CHECK (status IN ('proposed', 'active', 'rejected')),
    UNIQUE (invoice_id, position)
);
CREATE TABLE IF NOT EXISTS refund_expect (
    id INTEGER PRIMARY KEY,
    txn_id INTEGER REFERENCES txn (id) ON DELETE CASCADE,
    invoice_id INTEGER REFERENCES invoice (id) ON DELETE SET NULL,
    seller TEXT,
    amount TEXT NOT NULL,
    currency TEXT NOT NULL,
    bought_on TEXT,
    created_on TEXT NOT NULL,
    due_on TEXT NOT NULL,
    source TEXT NOT NULL CHECK (source IN ('manual', 'correction')),
    status TEXT NOT NULL CHECK (status IN ('open', 'matched', 'closed')),
    matched_txn_id INTEGER UNIQUE REFERENCES txn (id) ON DELETE SET NULL,
    pushed_on TEXT                  -- dzień wysłanego pusha o zaległości
);
-- jedno otwarte oczekiwanie na zakup
CREATE UNIQUE INDEX IF NOT EXISTS refund_expect_open ON refund_expect (txn_id)
    WHERE status = 'open';
