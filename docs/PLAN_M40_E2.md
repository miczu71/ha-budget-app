# M40 E2 — dzwonek, push i UI gwarancji i zwrotów

Dwie rozłączne paczki: W1 (dzwonek, push, dane) — sonnet-worker (ryzyko: push, pieniądze); W2 (UI) — haiku-worker.
Ścieżki względem `budget/app`. Fixtures tylko neutralne (Sklep X), repo PUBLIC. Teksty po polsku.

## Wykonawca W1

Pliki: `src/budget/inbox.py`, `src/budget/service.py`, `src/budget/warranty.py`, `src/budget/refunds.py`
(tylko gdy potrzeba), `tests/test_inbox_warranty.py` (nowy), `tests/test_push_refunds.py` (nowy),
`tests/test_warranty.py`.

1. `inbox.py`, trzy dostawcy w `PROVIDERS` (po `invoice_stale`):
   - `warranty_proposals`: jedna karta, gdy są propozycje: kind `warranty_proposals`, tytuł
     `Gwarancje do potwierdzenia: N`, count N, link `/faktury/gwarancje`, `info`.
   - `warranty_ending`: karta na gwarancję z `warranty.ending(conn, ctx.today)`: kind `warranty_ending:{id}`,
     tytuł `Kończy się gwarancja: {item} ({ends_on:%d.%m.%Y})`, detail z `summary.when(dni)` i kwotą,
     link `/faktury/gwarancje`, `info`. Bez pusha.
   - `refund_overdue`: karta na zwrot z `refunds.overdue(conn, ctx.today)`: kind `refund_overdue:{id}`,
     tytuł `Brak zwrotu: {seller lub "bez nazwy"}, {kwota w walucie zwrotu} (termin dd.mm.rrrr)`, `warn`,
     link `/faktury/zwroty`, krótki detail. Publiczna funkcja budująca jedną kartę (wzór `alert_item`),
     używana też przez push.
2. `service.push_alerts`: po alertach wydatków także zaległe zwroty, ten sam `alert_notify_service`,
   `push_lock`, `_click_data`, ta sama obsługa błędów (ReadTimeout = uznane za wysłane i przerwanie;
   błąd HTTP = następna wiadomość; brak połączenia = przerwanie całości, także zwrotów), karta błędu
   `alerts.PUSH_ERROR_KEY`, pomijanie kart ukrytych/usuniętych. Raz na oczekiwanie: osobny klucz kv z id
   (przycinany do wciąż zaległych). Wspólną wysyłkę wydziel zamiast kopiować pętlę. Błąd po udanej wysyłce
   zwrotu nie może zostać wyczyszczony przez wcześniejszą nieudaną wiadomość w sposób inny niż dziś dla alertów.
3. `warranty.propose`: najpierw usuwa propozycje (`status='proposed'`), których para (txn_id, invoice_id) nie
   spełnia już warunków (faktura odłączona od płatności albo płatność poza `CATEGORIES`, także w podziale,
   waluta nie PLN). Aktywne i odrzucone zostają. Po przełączeniu faktury na inną płatność propozycja powstaje
   od nowa przy tej płatności. Licznik zwracany = tylko faktycznie nowe pozycje (usunięcie i ponowne wstawienie
   nie może się zdarzać dla par nadal spełniających warunki).
4. Sprawdź import CSV (`web/routes_import.py` → serwis): jeśli po imporcie transakcji nie jest wołane
   `link_extras()` (pośrednio przez `load_invoices`), a da się to dodać w `service.py`, dodaj; jeśli wymaga to
   edycji pliku w `web/`, NIE edytuj, tylko opisz w raporcie.

Seamy testów: funkcje dostawców na `conn` (wzór `tests/test_inbox_invoices.py`), `Service.push_alerts` z
podstawionym `ha` (wzór istniejących testów pusha M39), `warranty.propose`.

Test: `uv run --extra dev pytest tests/test_inbox_warranty.py tests/test_push_refunds.py tests/test_warranty.py
tests/test_refunds.py <istniejące testy pusha i dzwonka> --basetemp=/dev/shm/m40w1 -q` (potem usuń basetemp),
`uv run --extra dev ruff check . && uv run --extra dev ruff format --check . && uv run --extra dev mypy`.

DONE: testy zielone, ruff i mypy czyste, raport z liczbą testów wg pytest.
NIE RÓB: plików w `web/`, migracji, bump wersji, CHANGELOG, commit.

## Wykonawca W2

Pliki: `src/budget/web/routes_invoices.py`, `src/budget/web/routes_transactions.py`,
`src/budget/web/templates/` (`_invoice_tabs.html`, `warranties.html`, `refunds.html`, `_txn_refund.html` nowe;
`invoices.html`, `transactions.html`, `base.html` jeśli trzeba podświetlić zakładkę),
`src/budget/web/static/app.css` (tylko gdy istniejące klasy nie wystarczą), `tests/test_web_warranty.py` (nowy).
API gotowe: `warranty.accept/reject/listing`, `refunds.expect/close/listing/RefundError`, `Service.link_extras()`.

1. Zakładki na ekranie Faktury: `_invoice_tabs.html` (wzór `_rules_tabs.html`): „Faktury” `/faktury`,
   „Gwarancje” `/faktury/gwarancje`, „Zwroty” `/faktury/zwroty`. Górna zakładka „Faktury” zostaje podświetlona
   na wszystkich trzech.
2. `/faktury/gwarancje`: sekcja propozycji (nazwa, kwota, data zakupu, link PDF gdy `has_pdf` →
   `/faktury/{invoice_id}/pdf` target=_blank, pole „miesięcy” domyślnie 24, przyciski „Dodaj” i „Odrzuć”) oraz
   aktywnych (nazwa, „do dd.mm.rrrr”, PDF, zmiana okresu w `<details>`, „Usuń”). Stan pusty z jednym zdaniem,
   skąd biorą się propozycje (faktury za elektronikę i wyposażenie od 200 zł). POST
   `/faktury/gwarancje/{id}/accept` (pole `months`) i `/reject`; `WarrantyError` → komunikat flash `error`.
3. `/faktury/zwroty`: otwarte (sprzedawca, kwota, termin, „po terminie” klasą `neg`, przycisk „Zamknij”),
   dopasowane (z linkiem do transakcji wpływu: `/transactions?date_from=D&date_to=D`), zamknięte. Stan pusty
   z instrukcją („zwracam” przy transakcji). POST `/faktury/zwroty/{id}/close`.
4. Lista transakcji: dla zaksięgowanych wydatków (warunek `ledger.EXPENSE_WHERE`, nie własna kopia) w kolumnie
   flag „zwracam” jako `<details>` (wzór `_txn_piggy.html`): kwota (domyślnie cała, przyjmuje przecinek),
   termin (`<input type=date>`, domyślnie dziś+14). Gdy jest otwarte oczekiwanie: zamiast formularza odnośnik
   „czekam na zwrot X do dd.mm” → `/faktury/zwroty`. POST `/transactions/{txn_id}/refund`: `refunds.expect`
   w `ledger.transaction`, potem `Service.link_extras()` (wpływ może już być w księdze), potem
   `panel.service.refresh_soon()`; błąd (RefundError, zła liczba, zła data) widoczny przy transakcji.
5. W `routes_transactions.py` po ręcznym wyborze i odłączeniu faktury, po zmianie kategorii (obie gałęzie)
   i po zapisie/wyczyszczeniu podziału wołaj `Service.link_extras()` (poza otwartą transakcją).
6. Po każdym POST gwarancji/zwrotu `panel.service.refresh_soon()`.
7. Układ 390 px bez poziomego przewijania strony; ikony tylko SVG; istniejące klasy `card`, `tap`, `small muted`.

Seamy testów: HTTP przez klienta testowego (wzór `tests/test_web_piggy.py` / `tests/test_web.py`).

Test: `uv run --extra dev pytest tests/test_web_warranty.py tests/test_web.py tests/test_invoices.py
--basetemp=/dev/shm/m40w2 -q` (potem usuń basetemp), ruff check, ruff format --check, mypy.

DONE: testy zielone, ruff i mypy czyste, raport z liczbą testów wg pytest.
NIE RÓB: `inbox.py`, `service.py`, `warranty.py`, `refunds.py`, migracji, bump wersji, CHANGELOG, commit.
