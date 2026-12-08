-- M41 E3b: ślad automatycznych przeliczeń kredytu w dniu zmiany stopy — wartości sprzed i po oraz
-- rata zapłacona w tym dniu. Jeden wiersz na zmianę. Addytywna — starsza wersja add-onu ją ignoruje.
CREATE TABLE loan_reprice (
    loan_id INTEGER NOT NULL REFERENCES loan (id) ON DELETE CASCADE,
    reset_date TEXT NOT NULL,
    quote_date TEXT NOT NULL,
    old_principal TEXT NOT NULL,
    old_principal_date TEXT NOT NULL,
    old_reference_rate TEXT NOT NULL,
    old_installment TEXT,
    old_first_payment_date TEXT,
    -- warunki z chwili przeliczenia: z nimi i wartościami „old_” odtwarza się zapłacone raty
    margin TEXT NOT NULL,
    installment_kind TEXT NOT NULL,
    last_payment_date TEXT NOT NULL,
    payment_day INTEGER NOT NULL,
    day_count TEXT NOT NULL,
    round_installment TEXT NOT NULL,
    principal TEXT NOT NULL,
    reference_rate TEXT NOT NULL,
    paid_interest TEXT NOT NULL,
    paid_principal TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE (loan_id, reset_date)
);
