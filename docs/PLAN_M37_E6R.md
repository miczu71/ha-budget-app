# M37 — poprawki z przeglądu przed wydaniem

Decyzja (user 2026-12-04): faktura `czesciowo` z `do_zaplaty > 0`, połączona z płatnością mniejszą niż
kwota faktury, zostaje w prognozie i dzwonku (kwota: `do_zaplaty` ze źródła).

## Wykonawca

Testy (z `budget/app` w worktree, venv z głównego klonu):
`BUDGET_OPTIONS_PATH=/nonexistent PYTHONPATH=src /config/addons/ha-budget-app/budget/app/.venv/bin/python -m pytest -q -p no:cacheprovider --basetemp=/dev/shm/m37-<paczka> <pliki testów>`
Test najpierw (czerwony), potem poprawka. Dane w testach neutralne i zmyślone. Komentarze po polsku.

### W1 (ryzyko: pieniądze) — `forecast.py`, `tests/test_forecast_invoices.py`
1. Skarbonka: faktury zastępujące termin serii pokrytej skarbonką są zerowane tylko do łącznego salda
   skarbonek tej serii (wspólny limit dla kilku faktur, w kolejności terminów); nadwyżka zostaje
   wydatkiem (np. `dataclasses.replace(bill, amount=reszta)` w `build`). Całkiem pokryta — jak dziś.
2. `held_bills`: termin starszy niż `as_of - schedule.MATCH_DAYS` dni nie jest uznawany za zdjęty z salda.
3. Faktura zapłacona przed terminem, niezaksięgowana: w `held_bills` datą do warunku „<= as_of” jest
   wcześniejsza z: termin faktury, termin zastąpionego szacunku serii (`replace_estimates` musi go oddać).
4. `replace_estimates`: przy dwóch seriach tego samego dostawcy kolejna faktura woli serię, której
   jeszcze żadna faktura nie zastąpiła. Przy jednej serii zachowanie bez zmian.
- DONE: test na każdy punkt (1–3 także przez `build`, gdy to tam jest błąd), cały plik testów i
  `tests/test_forecast.py` zielone.
- NIE RÓB: innych plików, commitów.

### W2 (ryzyko: migracja, dane) — `ledger.py`, `invoice_link.py`, `invoices.py`, `web/routes_invoices.py`, `web/templates/invoices.html` (tylko gdy konieczne), nowa `storage/migrations/034_*.sql`, `tests/test_invoice_link.py`, `tests/test_invoices.py`, `tests/test_inbox_invoices.py`, `tests/test_csv_import.py`
1. `ledger._drop_csv_txn`: powiązanie `txn_invoice` i odrzucenia `txn_invoice_reject` przechodzą na
   następcę (gdy następca ma już swoją fakturę, jego zostaje).
2. `invoice_link.unpaid`: faktura `czesciowo` z `due_amount > 0` zostaje także wtedy, gdy jest połączona z
   płatnością mniejszą niż `amount`. `nieoplacona` połączona znika jak dziś.
3. `routes_invoices`: `overdue` = faktura z `unpaid` i termin przed dziś.
4. Faktura nieobecna w pliku źródła: migracja 034 dodaje `invoice.missing_since TEXT`; `store` ustawia ją
   tylko dla źródeł, których plik wczytał się w całości (bez błędu i bez pominiętych pozycji), i czyści,
   gdy faktura wraca. `unpaid` pomija takie faktury. Historia i powiązania zostają.
5. Testy: `Service.sync` oraz start (`__main__`) faktycznie importują faktury.
- DONE: test na każdy punkt, wymienione pliki testów zielone.
- NIE RÓB: `forecast.py`, `tests/test_forecast*.py`, commitów.
