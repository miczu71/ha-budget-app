-- M37 E4: faktura (tabela `invoice`) dopasowana do płatności. Faktura i transakcja użyte najwyżej raz;
-- `chosen` = wybrana ręcznie przy niejednoznacznym. Addytywna.
CREATE TABLE IF NOT EXISTS txn_invoice (
    txn_id INTEGER PRIMARY KEY REFERENCES txn (id) ON DELETE CASCADE,
    invoice_id INTEGER NOT NULL UNIQUE REFERENCES invoice (id) ON DELETE CASCADE,
    status TEXT NOT NULL CHECK (status IN ('auto', 'chosen'))
);
-- „To nie ta faktura”: para odrzucona przez użytkownika nie łączy się ponownie
CREATE TABLE IF NOT EXISTS txn_invoice_reject (
    txn_id INTEGER NOT NULL REFERENCES txn (id) ON DELETE CASCADE,
    invoice_id INTEGER NOT NULL REFERENCES invoice (id) ON DELETE CASCADE,
    PRIMARY KEY (txn_id, invoice_id)
);
