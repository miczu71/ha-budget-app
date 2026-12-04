-- M37 E3: magazyn faktur za media (pliki /share/faktury/<źródło>/faktury.json, PDF-y obok).
-- Import nigdy nie kasuje: faktura, która zniknęła z pliku, zostaje w historii. Addytywna.
CREATE TABLE IF NOT EXISTS invoice (
    id INTEGER PRIMARY KEY,
    source TEXT NOT NULL,           -- nazwa katalogu źródła
    number TEXT NOT NULL,
    issued_on TEXT,                 -- daty ISO
    due_on TEXT,
    amount TEXT NOT NULL,           -- Decimal jako tekst: kwota przelewu
    due_amount TEXT NOT NULL,       -- Decimal jako tekst: do zapłaty
    gross TEXT,                     -- Decimal jako tekst: kwota z faktury, gdy różni się od przelewu
    status TEXT NOT NULL,           -- oplacona | nieoplacona | czesciowo | w_toku
    period_from TEXT,
    period_to TEXT,
    pdf TEXT,                       -- nazwa pliku w katalogu źródła
    first_seen TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (source, number)
);
