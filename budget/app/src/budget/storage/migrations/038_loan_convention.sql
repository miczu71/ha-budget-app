-- M41 E1: konwencja banku na kredycie — wskaźnik, cykl zmiany stopy, liczenie dni i zaokrąglenie raty
-- równej. Domyślne = dotychczasowe zachowanie. Addytywna — starsza wersja add-onu ją ignoruje.
ALTER TABLE loan ADD COLUMN reference_index TEXT NOT NULL DEFAULT 'WIBOR3M'
    CHECK (reference_index IN ('WIBOR3M', 'POLSTR1M'));
ALTER TABLE loan ADD COLUMN reset_months INTEGER NOT NULL DEFAULT 3 CHECK (reset_months IN (1, 3));
ALTER TABLE loan ADD COLUMN day_count TEXT NOT NULL DEFAULT '30E360'
    CHECK (day_count IN ('30E360', 'ACT365'));
ALTER TABLE loan ADD COLUMN round_installment TEXT NOT NULL DEFAULT '0.01'
    CHECK (round_installment IN ('0.01', '1'));
-- pierwsza rata wyznaczona później niż najbliższy dzień raty po `principal_date`; NULL = jak dotąd
ALTER TABLE loan ADD COLUMN first_payment_date TEXT;
