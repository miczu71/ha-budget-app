# M40 E3 — faktury korygujące → oczekiwane zwroty

Kontrakt w `faktury.json` (opcjonalny): `"rodzaj"`: brak/`"faktura"` albo `"korekta"`; `"koryguje"`: numer
faktury pierwotnej albo null. Korekta: `kwota` dodatnia = ile sprzedawca ma oddać. (ROADMAP nazywa te pola
`kind`/`corrects` — to nazwy kolumn; klucze pliku zostają po polsku jak reszta formatu.)

Wdrożenie stacku **po** wydaniu 0.84.0: Budżet 0.83.0 nie zna `rodzaj` i mógłby połączyć korektę z wydatkiem.

## Wykonawca (sonnet-worker, TDD; ryzyko: migracja, pieniądze)

Pliki (w `budget/app`): `src/budget/storage/migrations/037_invoice_correction.sql` (nowy), `src/budget/invoices.py`,
`src/budget/invoice_link.py`, `src/budget/warranty.py`, `src/budget/refunds.py`, `src/budget/service.py`,
`src/budget/web/routes_invoices.py`, `src/budget/web/templates/invoices.html`,
`src/budget/web/templates/refunds.html`, testy `tests/test_invoices.py`, `tests/test_refunds.py`,
ewentualnie testy web/link.

1. Migracja 037 (addytywna): `ALTER TABLE invoice ADD COLUMN kind TEXT NOT NULL DEFAULT 'faktura'`,
   `ADD COLUMN corrects TEXT`.
2. `invoices.py`: `Invoice.kind` (`'korekta'` tylko gdy `rodzaj == "korekta"`, inaczej `'faktura'`),
   `Invoice.corrects` (`_text(koryguje)`); zapis i porównanie w `store`.
3. `invoice_link.py`: korekta nie jest kandydatem do łączenia z płatnością (automat i wybór ręczny: `_free`)
   ani nieopłaconą fakturą (`unpaid`). `warranty.propose` pomija korekty (także ręcznie powiązane wcześniej).
4. `refunds.from_corrections(conn, today) -> int`: dla każdej korekty z `amount > 0`, znaną walutą,
   bez wiersza `refund_expect` z jej `invoice_id` (dowolny status — zamknięty nie wraca), wystawionej
   nie dawniej niż 60 dni przed `today` (`issued_on` NULL → bierzemy):
   - faktura pierwotna: ten sam `source`, `kind='faktura'`, numer == `corrects` albo zaczyna się od
     `corrects + " ("`; gdy obie strony mają `seller_nip`, musi być równy; dokładnie jeden kandydat,
     inaczej brak. Płatność pierwotnej: `txn_invoice` → `txn_id`, `bought_on` = dzień transakcji;
     bez płatności `bought_on` = `issued_on` pierwotnej, a gdy brak — `issued_on` korekty.
   - gdy na tej płatności jest już oczekiwanie bez `invoice_id`, w statusie `open` (dowolna kwota) albo
     `matched` z kwotą ±1,00: tylko dopisz mu `invoice_id` (bez nowego wiersza). Gdy na płatności jest otwarte
     oczekiwanie innej korekty (indeks: jedno `open` na `txn_id`), nowe powstaje z `txn_id = NULL`.
   - inaczej INSERT: `source='correction'`, `status='open'`, `seller` = merchant płatności albo seller
     korekty, `amount`, `currency`, `created_on=today`, `due_on=today+14`.
   Zwraca liczbę nowych wierszy.
5. `service.link_extras`: `from_corrections(conn, self.now().date())` przed `refunds.match`; w logu liczba.
6. UI (po polsku, istniejące klasy CSS, bez nowego CSS jeśli się da): lista faktur oznacza korektę
   etykietą „korekta” (z numerem korygowanej, gdy znany); na zakładce Zwroty wiersz ze źródła
   `correction` ma dopisek „z korekty” i link do PDF, gdy jest (także gdy `txn_id` NULL strona się renderuje).

Seamy testów: `invoices.load/store`, `refunds.from_corrections/match` na `conn` z conftest,
`invoice_link` (publiczne dopasowanie), `warranty.propose`, strona `/faktury` i `/faktury/zwroty`.
Przypadki: brak `rodzaj` = faktura; korekta nie łączy się z wydatkiem o tej samej kwocie; powiązana
i niepowiązana pierwotna; brak pierwotnej; numer z dopiskiem „ (NIP)”; dwie pierwotne = brak; drugi przebieg
bez duplikatu; zamknięte nie wraca; ręczne oczekiwanie przejmuje korektę; korekta starsza niż 60 dni pominięta;
wpływ sprzed przetworzenia korekty (po zakupie) dopasowuje się od razu.

Test: w `budget/app`: `uv run --extra dev pytest tests/test_refunds.py tests/test_invoices.py tests/test_invoice_link.py
tests/test_warranty.py --basetemp=/dev/shm/m40e3 -q -p no:cacheprovider` (dodaj dotknięte testy web);
`uv run --extra dev ruff check . && uv run --extra dev ruff format --check . && uv run --extra dev mypy`.
Fixtures tylko neutralne (Sklep X), repo PUBLIC.

DONE: nowe testy zielone, ruff i mypy czyste, raport z liczbą testów wg pytest.
NIE RÓB: stack `/truenas/stacks`, bump wersji, CHANGELOG, commit, push dla zwrotów (jest z E2).

## Stack `faktury-sklepy` (rodzic)

`reader.py`: schemat i prompt z `korekta` (true tylko dla korekty **zmniejszającej** należność) i `koryguje`;
korekta: `kwota` = wartość do zwrotu, bez pozycji; `faktura=false` nadal dla korekt podwyższających.
`feed.py`: `rodzaj`/`koryguje` w wpisie; klucz duplikatu bez zmian. Parser lokalny (banki) bez zmian.
Test: `python3 -B -m unittest test_stack`. Rollback: pliki `.bak-<data>` + `up -d --build`.
Już odrzucone korekty (`nie-faktura` w state.json) nie są czytane ponownie.
