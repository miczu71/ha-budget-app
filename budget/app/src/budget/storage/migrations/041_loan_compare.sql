-- M42 E1: z którym (poprzednim) kredytem porównywać koszt odsetek; NULL = bez porównania.
-- Addytywna — starsza wersja add-onu ją ignoruje.
ALTER TABLE loan ADD COLUMN compare_loan_id INTEGER REFERENCES loan (id);
-- Punkt startu porównania: kapitał, data i pierwsza rata z chwili jego włączenia.
ALTER TABLE loan ADD COLUMN compare_principal TEXT;
ALTER TABLE loan ADD COLUMN compare_principal_date TEXT;
ALTER TABLE loan ADD COLUMN compare_first_payment_date TEXT;
