# Budżet M43 — harmonogram spłaty z banku (PDF ING) — ROADMAP

## Context
ING udostępnia teraz PDF „Harmonogram spłaty kredytu”. Dziś harmonogram w Budżecie liczy add-on z parametrów
(`loan.schedule`), a raty i ubezpieczenie w seriach od 2027-01 są zgadywane (M41). Bankowy PDF ma co do grosza:
ratę, kapitał, odsetki, saldo i składkę „Ub. Ochronne” (malejącą co miesiąc) — 300 rat do 15.12.2051.
Cel: przycisk na karcie kredytu → podgląd → zatwierdzenie; bankowe kwoty stają się planem serii raty i ubezpieczenia,
a parametry kredytu się korygują. Decyzje usera (2026-12-22): **pełny import**, **PDF nie zostaje na dysku** (tylko dane).

Format (sprawdzony `pypdf` na przykładzie): nagłówek „Data: DD.MM.RRRR”, „Oprocentowanie: X,XXXX%”, „Kwota udzielonego
kredytu”, wiersze `DD.MM.RRRR Płatność <suma> PLN <kapitał> PLN <odsetki> PLN <saldo> PLN` i `DD.MM.RRRR Ub. Ochronne <kwota>`,
liczby z `\xa0` jako separatorem tysięcy. Rata równa do złotówki, pierwsza i ostatnia łamane.

## Podejście
Repo `/config/addons/ha-budget-app` (publiczne, gałąź `main`), praca przez skill `roadmap` (workery + verifier).

**E1 — parser + schemat**
- Nowy `budget/app/src/budget/loan_bank.py`: `parse(text) -> BankSchedule(doc_date, rate, rows, insurance)`;
  `rows: list[loan.Installment]` (dzień, odsetki, kapitał, saldo), `insurance: dict[date, Decimal]`.
  Walidacja: suma = kapitał + odsetki, saldo[n-1] − kapitał[n] = saldo[n], ostatnie saldo 0; błąd → `LoanError` z numerem wiersza.
  Dane klienta (imię, NRB) ignorowane i nigdzie nie zapisywane. Tekst z PDF: przenieść `promo_watch.pdf_text` do wspólnego
  miejsca (np. `budget/pdf.py`) i użyć w obu.
- Migracja `042_loan_bank.sql`: jedna tabela `loan_bank(loan_id PK, doc_date, rate, insurance_series_id, rows JSON, imported_at)`
  (zmiana wobec pierwszego planu: wiersze jako JSON, seria ubezpieczenia w tej samej tabeli).

**E2 — upload i podgląd**
- `web/routes_loan.py`: `POST /loan/{id}/bank-schedule` (`UploadFile`, limit 5 MB, tylko PDF, wzorzec jak
  `routes_import.import_csv`) → parsuje, trzyma wynik w kv (`loan_bank_pending:{id}`), renderuje podgląd:
  liczba rat, zakres dat, zmiany parametrów stare → nowe (kapitał i dzień = saldo po ostatniej racie ≤ dziś albo kwota
  udzielona i data umowy; stawka ref. = oprocentowanie − marża; rata = najczęstsza suma; pierwsza/ostatnia rata;
  ACT365; zaokrąglenie „1”), wybór serii ubezpieczenia. `POST …/bank-schedule/confirm` zapisuje wiersze i parametry
  w jednej `transaction(conn)`, czyści kv. Bajty PDF-u nie trafiają na dysk.
- `loan.html`: na karcie kredytu formularz `enctype=multipart/form-data` „Wgraj harmonogram z banku (PDF)” +
  pole „Seria ubezpieczenia” w edycji kredytu.

**E3 — użycie danych banku**
- `loan.effective_schedule(conn, lo)`: wiersze banku, dopóki są aktualne (stopa kredytu = stopa z PDF-u i brak
  `loan_reprice` z `reset > doc_date`), inaczej `schedule(lo)` jak dziś.
- `loan.series_plans`: plan serii raty z `effective_schedule` + plan serii ubezpieczenia z `insurance` (gdy aktualne).
  Dzięki temu `recurring/schedule.py`, `flex.py`, `snapshot.py` dostają kwoty bez zmian w nich.
- Karta: podsumowanie (`summary`) i dzwonek drift na `effective_schedule`; znacznik „wg harmonogramu banku z DD.MM”;
  w `<details>` Harmonogram kolumna różnicy bank − wyliczenie. Kalkulator/porównanie (`loan_sim`, `loan_compare`) bez zmian.

**E4 — wydanie** 0.87.0: `simplify` → `code-review` → `release` → weryfikacja na żywo.

## Ryzyka i prywatność
- Repo publiczne: testy na syntetycznym tekście (zmyślone kwoty, bez nazwiska/NRB); prawdziwy PDF tylko w
  sprawdzeniu lokalnym ze scratchpadu, nigdy w repo. Hook pre-commit musi istnieć.
- Inny układ PDF (inny bank, zmiana szablonu) → czytelny błąd zamiast cichego importu.
- Rollback: migracja tylko dodaje tabele/kolumnę; usunięcie wierszy `loan_bank*` przywraca dzisiejsze zachowanie.

## Weryfikacja
- `BUDGET_OPTIONS_PATH=/nonexistent .venv/bin/python -m pytest -q --basetemp=/dev/shm/…` + ruff + mypy;
  nowe testy: parser (łamane raty, walidacja łańcucha sald, zły PDF), plan serii ubezpieczenia, przejście na wyliczenie
  po przeliczeniu stopy, trasa upload → podgląd → zatwierdzenie (`test_web_loan.py`).
- Lokalnie: skrypt w scratchpadzie parsuje prawdziwy PDF → 300 rat, 300 składek, saldo końcowe 0, suma kapitału = kwota udzielona.
- Dev panel (devserve + Playwright): upload, podgląd, zatwierdzenie, karta i Harmonogram.
- Na żywo po wydaniu: upload PDF-u w panelu (Playwright, `browser_file_upload`), sprawdzenie kwot serii na styczeń
  (rata pierwsza i składka z PDF-u) w `/recurring`.

## Stan
- 2026-12-22: E1–E3 zrobione w kodzie (loan_bank.py, trasy `/loan/{id}/bank-schedule[/confirm|/cancel]`, blok na karcie), testy `test_loan_bank.py`; parser sprawdzony na prawdziwym PDF (300 rat, łańcuch sald do 0). Zostaje E4: simplify → code-review → release 0.87.0 → weryfikacja na żywo.
- Nie robimy: `effective` nie podmienia `loan_sim`/`loan_compare` (kalkulator liczy dalej z parametrów kredytu); dni/zaokrąglenie kredytu bez zmian (korekta tylko kapitał, stawka, rata, daty).
- 2026-12-22: ZAMKNIĘTY. 0.87.0 wydane (tag v0.87.0), zainstalowane, harmonogram zatwierdzony w panelu na żywo; konsola bez błędów. Niesprawdzone: widok mobilny.
- Do sprawdzenia: 15.01.2027 przeliczenie POLSTR 1M (`record_reprice`) unieważni harmonogram banku (`current()` → reset > doc_date) — wtedy wgrać nowy PDF; rata w styczniu z serii = wartość z PDF-u. Prognoza `loan_sim` („Od 15.01 rata ≈ …”) liczy z parametrów kredytu, nie z PDF-u — celowo.
