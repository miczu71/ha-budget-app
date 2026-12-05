# M40 E1 — dane gwarancji i zwrotów

## Wykonawca (sonnet-worker, TDD; ryzyko: migracja, pieniądze)

Pliki: `budget/app/src/budget/storage/migrations/036_warranty_refund.sql` (nowy), `budget/app/src/budget/warranty.py`
(nowy), `budget/app/src/budget/refunds.py` (nowy), `budget/app/src/budget/service.py` (wywołanie po
synchronizacji), `budget/app/tests/test_warranty.py`, `budget/app/tests/test_refunds.py` (nowe).

Migracja 036 (tylko dodaje, `CREATE TABLE IF NOT EXISTS`, kwoty jako TEXT Decimal, daty ISO):
- `warranty(id, txn_id → txn ON DELETE CASCADE, invoice_id → invoice ON DELETE CASCADE, position INTEGER NOT NULL
  (pozycja z `invoice_item`; -1 = cała faktura), item TEXT, amount TEXT, bought_on TEXT, months INTEGER NOT NULL
  DEFAULT 24, ends_on TEXT, status CHECK IN ('proposed','active','rejected'), UNIQUE(invoice_id, position))`.
- `refund_expect(id, txn_id NULL → txn ON DELETE CASCADE, invoice_id NULL → invoice ON DELETE SET NULL, seller TEXT,
  amount TEXT, currency TEXT, bought_on TEXT, created_on TEXT, due_on TEXT, source CHECK IN ('manual','correction'),
  status CHECK IN ('open','matched','closed'), matched_txn_id INTEGER UNIQUE NULL → txn ON DELETE SET NULL)`.
  Częściowy unikalny indeks: jedno `open` na `txn_id`.

`warranty.py`:
- `propose(conn) -> int`: faktury z `txn_invoice` (waluta faktury `PLN`), których płatność ma `category_id`
  (albo którąś część w `txn_split`) w 161 (Elektronika) lub 122 (Wyposażenie i remont). Z pozycjami: każda pozycja
  o kwocie ≥ 200,00 osobno; bez pozycji: jedna propozycja `position=-1` z kwotą `gross` albo `amount`, gdy ≥ 200,
  nazwa = sprzedawca. `bought_on` = `coalesce(tx_date, booking_date)` płatności. `INSERT OR IGNORE`: odrzucone
  i aktywne nie wracają. Zwraca liczbę nowych.
- `accept(conn, id, months=24)`: status `active`, `ends_on` = `bought_on` + months miesięcy (dzień przycięty do
  końca miesiąca, wzór `loan._shift`); months 1..240, inaczej `WarrantyError`. Działa też na `active` (edycja).
- `reject(conn, id)`.
- `ending(conn, today, days=30)`: aktywne z `today <= ends_on <= today+days`, po `ends_on`.
- `listing(conn)`: proposed i active (dataclass `Warranty` z polami tabeli + `has_pdf`).

`refunds.py`:
- `expect(conn, txn_id, amount: Decimal | None, today, due_on: date | None = None) -> int`: transakcja musi być
  zaksięgowanym wydatkiem (`ledger.EXPENSE_WHERE`); amount domyślnie |kwota|, 0 < amount ≤ |kwota|;
  due domyślnie today+14, due ≥ today; drugie otwarte na tę samą transakcję → `RefundError` (komunikaty po polsku).
  `seller` = `txn.merchant`, `bought_on` = dzień transakcji, `source='manual'`.
- `match(conn) -> int`: otwarte po `due_on`, `id`. Kandydat: `status='BOOK'`, kwota > 0, ta sama waluta,
  |wpływ − oczekiwane| ≤ 1,00, dzień w [bought_on, due_on+30], `transfer_group IS NULL`, nieużyty w innym
  oczekiwaniu, ten sam sprzedawca. „Ten sam”: `categorize.merchants.words(merchant)` obu stron, równe pierwsze słowo
  o długości ≥ 3 (puste → brak dopasowania). Kilka kandydatów → najwcześniejszy dzień, potem id. Wynik:
  `status='matched'`, `matched_txn_id`. `bought_on` NULL (korekta bez zakupu) → od `created_on`.
- `overdue(conn, today)`: `open` z `due_on < today`.
- `close(conn, id)`: ręczne `closed`. `listing(conn)`: wszystkie, otwarte najpierw (dataclass `Refund`).

`service.py`: metoda `link_extras()` (w `ledger.transaction`, wyjątek tylko logowany, wzór `link_invoices`)
wołająca `warranty.propose` i `refunds.match`; wołana tam, gdzie po synchronizacji idzie `import_invoices()` →
`detect_series()` (ok. linii 149) oraz po ręcznym imporcie/wczytaniu faktur (`load_invoices`).

Seamy testów: funkcje publiczne `warranty.*`, `refunds.*` na `conn` z conftest (migracje na świeżej bazie),
`Service.link_extras` (błąd nie wychodzi na zewnątrz).
Przypadki: próg 199,99/200,00; bez pozycji; inna kategoria; podział z częścią w 122; ponowne `propose` bez
duplikatu i bez powrotu odrzuconych; `accept` 31.01 + 1 mies.; `ending` na granicach; `expect` walidacje;
`match` kwota ±1,00/1,01, inny sprzedawca, okno dat, jeden wpływ nie zamyka dwóch, przelew własny pominięty;
`overdue` w dniu terminu = nie.

Test: w `budget/app`: `uv run pytest tests/test_warranty.py tests/test_refunds.py tests/test_invoices.py
--basetemp=/dev/shm/m40` ; `uv run ruff check . && uv run ruff format --check . && uv run mypy`.
Fixtures tylko neutralne (Sklep X), repo PUBLIC.

DONE: nowe testy zielone, ruff i mypy czyste, raport z dokładną liczbą testów wg pytest.
NIE RÓB: UI, dzwonek, push, parser faktur/stack, bump wersji, CHANGELOG, commit.
