-- M43 E1: harmonogram spłaty wgrany z PDF-u banku (raty, kapitał, odsetki, saldo, składka
-- ubezpieczenia). Addytywna — starsza wersja add-onu ją ignoruje. `rows` to JSON:
-- [[dzień, rata, kapitał, odsetki, saldo, ubezpieczenie], ...]; sam PDF nie jest przechowywany.
CREATE TABLE loan_bank (
  loan_id             INTEGER PRIMARY KEY REFERENCES loan (id),
  doc_date            TEXT NOT NULL,
  rate                TEXT NOT NULL,
  insurance_series_id INTEGER,
  rows                TEXT NOT NULL,
  imported_at         TEXT NOT NULL
);
