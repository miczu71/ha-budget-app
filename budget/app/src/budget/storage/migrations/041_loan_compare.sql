-- M42 E1: z którym (poprzednim) kredytem porównywać koszt odsetek; NULL = bez porównania.
-- Addytywna — starsza wersja add-onu ją ignoruje.
ALTER TABLE loan ADD COLUMN compare_loan_id INTEGER REFERENCES loan (id);
