# M42 — harmonogram w kalkulatorze nadpłaty + porównanie kosztu odsetek (0.86.0)

Kolejność: E0 harmonogram w kalkulatorze → E1 silnik porównania → E2 karta; jedno wydanie.
Warunki kredytów użytkownika nie trafiają do repo; testy na danych syntetycznych.

## Status (2026-12-08) — ZAMKNIĘTY
- E0 ✅ `5589e19` — harmonogram w kalkulatorze (verifier ACCEPT).
- E1 ✅ `8a11212` — silnik porównania (verifier ACCEPT). Dodane względem planu: zmiana obowiązująca w dniu startu
  bez zapisanego notowania bierze stawkę ze starego kredytu (historia WIBOR 3M wstecz ma tylko końce miesięcy).
- E2 ✅ `ec595e8` — karta porównania (verifier ACCEPT). Pełny pytest po scaleniu: 2384 passed, ruff czysto.
- M42-release 🔶 — `simplify` ✅ `40f36d3` (2386 passed, ruff/mypy czysto); recenzje i sprawdzenie w przeglądarce
  zrobione. Harmonogram w kalkulatorze liczy teraz różnicę względem `loan.schedule` (bez `Result.plain`).
- M42-release-fix ✅ `9224e51` (verifier ACCEPT) + druga runda po code-review; 2423 passed, ruff/mypy czysto.
  Punkt startu porównania jest zapisywany w 041; `PLAN_M42_release_fix.md`.
- Wydanie 0.86.0 ✅ `62709f5` — zainstalowane 2026-12-08, CI zielone, porównanie włączone w panelu, log i konsola bez błędów.
- 0.86.1 ✅ `6aaeb53` — pole na datę zmiany oprocentowania porównywanego kredytu; na żywo widoczne, CI zielone.
- ZAMKNIĘTY 2026-12-08: data wpisana w panelu, karta liczy, „do dziś” 0 przed pierwszą ratą, konsola czysta.
  Otwarte po zamknięciu: po pierwszej racie „do dziś” = różnica tej raty; re-sync design-systemu (`.cmp-*`, `.nowrap`).

## Kontekst
Ogólnie: kredyt można porównać z innym, zarchiwizowanym. Cel: widzieć narastająco różnicę
w odsetkach. Decyzje z wywiadu (2026-12-08):
- **Baza porównania:** ten sam kapitał startowy i te same daty rat co nowy kredyt; różni się tylko stopa:
  WIBOR 3M + marża poprzedniego kredytu, zmiana co `reset_months` poprzedniego od jego `rate_reset_date`,
  jego liczenie dni i zaokrąglenie raty.
- **Tylko odsetki** (bez nagród, ubezpieczeń, prowizji).
- **Horyzont:** narastająco do dziś z faktycznych notowań + prognoza do końca przy dzisiejszych stopach,
  oznaczona jako szacunek. Przed pierwszą ratą karta mówi wprost, że „do dziś” to jeszcze 0.
- **Miejsce:** tylko karta na ekranie Kredyt (bez sensora i czatu).

## E0 — harmonogram wszystkich rat w kalkulatorze nadpłaty — Wykonawca: `haiku-worker`
Prośba usera (2026-12-08): w karcie „Nadpłacić czy oszczędzać” nad rozwijaną listą wariantów POLSTR/WIBOR
rozwijany harmonogram wszystkich rat, przeliczany przy każdej zmianie pól (nadpłata dziś/co miesiąc, wariant,
zmiana wskaźnika, marża, „zmiany od”). Wiersz jak w harmonogramie karty + nadpłata + różnica raty.
- `loan_sim.py`: `Result` dostaje `plain: Outcome` = `loan.run(lo, balance, prev, when, Scenario(), seed)`
  (harmonogram bez żadnych zmian z kalkulatora = to, co w karcie); `simulate` liczy go raz.
- `web/templates/_loan_macros.html` (nowy): przeniesiony `inst_row(i, ref=None)` z `loan.html`; z `ref`
  (rata z `plain` z tego samego dnia) dopisuje „nadpłata X” (gdy `i.extra > 0`), „saldo Y” i różnicę raty
  (`+/−` zł; brak wiersza w `plain` → bez różnicy). `loan.html` importuje makro — wygląd karty bez zmian.
- `_loan_calc.html`: nad `<details class="wibor-table">` nowy `<details>` „Harmonogram rat po zmianach
  (N rat, ostatnia MM.RRRR)” z wszystkimi `sim.scen.rows`; stan otwarcia trzymany w ukrytym polu
  `schedule` formularza (ten sam wzór `ontoggle` co `table`, bez przeładowania przy samym zamknięciu).
  `loan.html`: `<input type="hidden" name="schedule" value="0">`; `routes_loan.calc` przekazuje
  `schedule_open`.
- Testy: `test_loan_sim.py` — `plain` = `loan.schedule` od dziś przy pustym scenariuszu; nadpłata co
  miesiąc → `extra` w wierszach; `test_web_loan.py` — `/loan/{id}/calc?schedule=1&monthly=1000` zawiera
  wszystkie raty, „nadpłata” i różnicę; `schedule=0` → `<details>` zamknięty.
- DONE: testy zielone, karta kredytu renderuje się jak przed zmianą (test istniejący).
- NIE RÓB: zmian w `loan.run`, w tabeli wariantów, w wyniku/werdykcie kalkulatora.
- Commit: `feat(M42): harmonogram wszystkich rat w kalkulatorze nadpłaty`.
Rollback: `git revert`.

## E1 — silnik porównania (fundament) — Wykonawca: `sonnet-worker` (ryzyko: pieniądze, migracja)
Pliki:
- `budget/app/src/budget/storage/migrations/041_loan_compare.sql`: `ALTER TABLE loan ADD COLUMN
  compare_loan_id INTEGER REFERENCES loan(id)` (addytywna, NULL = brak porównania).
- `loan.py`: pole `Loan.compare_loan_id: int | None = None`, `_row`, `save(..., compare_loan_id)` (walidacja:
  istniejący kredyt, ≠ ten sam), bez zmian w liczeniu harmonogramu.
- nowy `loan_compare.py`:
  - `start(conn, lo) -> (principal, date)`: kapitał/data początkowe = `old_principal/old_principal_date`
    pierwszego śladu z `loan.reprices`, inaczej `lo.principal/principal_date`.
  - `actual(conn, lo)`: raty nowego kredytu = `loan.history(conn, lo)` + `loan.schedule(lo)` (to samo co ekran).
  - `baseline(lo, old, quotes, today)`: `replace(lo, reference_index="WIBOR3M", margin=old.margin,
    day_count=old.day_count, round_installment=old.round_installment, installment=None,
    rate_reset_date=None, first_payment_date=lo.first_payment_date)`; liczone odcinkami między dniami zmiany
    (`old.rate_reset_date + k·old.reset_months`): w każdym odcinku `loan.run(seg, saldo, prev, prev)` ze
    stawką = notowanie WIBOR 3M z `wibor.fixing_day(reset, "WIBOR3M")` (ostatnie ≤ tego dnia z
    `rate_history.quotes`); po dziś stawka = ostatnie notowanie. Brak notowania na dany reset → `None` z
    powodem (karta pokazuje komunikat, nie zmyśla).
  - `Comparison` (dataclass): wiersze `(dzień, odsetki_nowy, odsetki_bazy, narastająco_nowy, narastająco_bazy,
    prognoza: bool)`, `saved_to_date`, `saved_total`, `next_reset`.
  - `compare(conn, lo, today) -> Comparison | None` (None, gdy brak `compare_loan_id`).
- `web/routes_loan.py`: pole `compare_loan_id` w `save`; lista zarchiwizowanych kredytów do selecta.
- `web/templates/loan.html`: w formularzu edycji select „Porównaj odsetki z: [—, zarchiwizowane kredyty]”.
- Testy (TDD, `tests/test_loan_compare.py` + dopisek w `test_loan.py`): (1) przy identycznych stopach
  różnica = 0; (2) reset WIBOR co 3 mies. bierze notowanie z dnia fixingu i przelicza ratę; (3) wiersze po
  `today` mają `prognoza=True`, `saved_to_date` liczy tylko ≤ today; (4) brak notowania → None z powodem;
  (5) start z pierwszego śladu przeliczenia; (6) migracja + zapis/odczyt `compare_loan_id`, odrzucenie
  samego siebie.
- Komenda testu: `cd budget/app && uv run pytest -q --basetemp=/dev/shm/m42 tests/test_loan_compare.py
  tests/test_loan.py tests/test_web_loan.py` (plik po pliku, gdy /dev/shm się zapcha).
- DONE: testy zielone, `ruff`/`mypy` jak w CI, pełny pytest zielony.
- NIE RÓB: zmian w `loan.run`/`schedule` (ekran Kredyt ma się nie zmienić co do grosza), w `wibor.py`,
  sensorze, czacie; żadnych danych usera w repo.
- Commit: `feat(M42): silnik porównania odsetek z kredytem porównawczym`.
Rollback: `git revert`; kolumna NULL-owa nieszkodliwa dla 0.85.0.

## E2 — karta na ekranie Kredyt — Wykonawca: `haiku-worker`
- `web/routes_loan.py`: `comparisons={lo.id: loan_compare.compare(conn, lo, today)}` w `loan_page`.
- `web/charts.py`: `compare_chart(rows, today)` — dwie linie narastająco (kolory jak `RATE_COLORS`), część
  prognozy przerywana; wzór: `rate_chart`/`networth_line`.
- nowy `web/templates/_loan_compare.html` + include w `loan.html` pod kartą kredytu: dwie liczby
  („do dziś”, „szacunek do końca, przy dzisiejszych stopach”), wykres, `<details>` z tabelą rat
  (data, odsetki nowego, odsetki bazy, różnica, znacznik prognozy); stan „brak rat jeszcze” i „brak notowania”.
  Klasy z `app.css`/DESIGN.md, bez nowych kolorów.
- Testy: `test_web_loan.py` — karta renderuje się z porównaniem i bez; komunikat przy braku notowania.
- DONE/NIE RÓB jak E1; commit `feat(M42): karta porównania odsetek na ekranie Kredyt`.

## Wydanie 0.86.0
`simplify` → `code-review` (+ silent-failure-hunter, pr-test-analyzer, security na `<baza>..HEAD`) → `release` →
na żywo: w formularzu aktywnego kredytu „Porównaj z: poprzedni”, karta widoczna, brak błędów w logu.
Zamknięcie: ROADMAP.md (M42) i notatka pamięci.

## Weryfikacja
- pytest z listy wyżej + pełny bieg; przy wspólnej stopie różnica 0 zł.
- Na żywo po pierwszej racie: „do dziś” = różnica tej raty.
