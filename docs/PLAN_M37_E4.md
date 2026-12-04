# M37 E4 — ekran „Faktury” i dopasowanie do płatności

Kontrakt źródła: `ROADMAP_M37.md`. Kod w `budget/app/src/budget/`, testy w `budget/app/tests/`.
Bez wydania (jedno po E6).

## Reguła dopasowania (decyzja użytkownika 2026-12-04)

1. **Numer faktury w tytule płatności łączy przy dowolnej kwocie i dacie.** Różnicę kwot widać przy
   transakcji i na liście.
2. Bez numeru: kwota = `amount` albo `amount` + znana opłata dostawcy (Tauron 1,24 zł), dzień płatności
   w [wystawienie, termin + 3 dni] (bez terminu: wystawienie + 3), dokładnie jeden kandydat po obu stronach.

## Wykonawca (paczka „ryzyko”: migracja i pieniądze → sonnet-worker, potem claimcheck i verifier)

**Pliki:** nowe `storage/migrations/033_txn_invoice.sql`, `invoice_link.py`,
`web/templates/invoices.html`, `tests/test_invoice_link.py`; edycje `service.py`, `nav_layout.py`,
`web/routes_invoices.py`, `web/routes_transactions.py`, `web/templates/_txn_category.html`,
`web/templates/transactions.html`, `web/static/app.css` (tylko gdy istniejące klasy nie wystarczą).
Nic więcej (poza ewentualną poprawką istniejącego testu, który wylicza zakładki).

**Migracja 033** (tylko dodaje, wzór `019_lidl.sql`, komentarz po polsku):
`txn_invoice(txn_id INTEGER PRIMARY KEY REFERENCES txn(id) ON DELETE CASCADE, invoice_id INTEGER NOT NULL
UNIQUE REFERENCES invoice(id) ON DELETE CASCADE, status TEXT NOT NULL CHECK (status IN ('auto','chosen')))`;
`txn_invoice_reject(txn_id … ON DELETE CASCADE, invoice_id … ON DELETE CASCADE, PRIMARY KEY (txn_id, invoice_id))`.

**`invoice_link.py`** (wzór `lidl_link.py`):
- `VENDORS`: `tauron` → etykieta „Tauron”, wzorce `("tauron",)`, opłata `Decimal("1.24")`;
  `mpwik` → „MPWiK”, `("mpwik", "wodociag")`, bez opłaty. `label(source)`: etykieta, dla nieznanego
  źródła `source.upper()`. Nieznane źródło nie jest dopasowywane (jest tylko na liście).
- Płatność dostawcy: `status = 'BOOK' AND transfer_group IS NULL AND amount LIKE '-%'`, wzorzec w
  `fold(description || ' ' || coalesce(counterparty_name,'') || ' ' || coalesce(merchant,''))`
  (jak `lidl_link._expense`). Dzień = `coalesce(tx_date, booking_date)`.
- Do dopasowania tylko faktury z `amount > 0`, niepołączone. Transakcja niepołączona. Para z
  `txn_invoice_reject` nigdy.
- Numer w tekście (`description` + `counterparty_name`): grupy alfanumeryczne numeru, między nimi
  dowolny ciąg znaków niealfanumerycznych (także pusty), bez rozróżniania wielkości liter, a przed i po
  całości nie może stać znak alfanumeryczny (numer `…/1` nie trafia w `…/12`). Numer krótszy niż
  6 znaków alfanumerycznych nie jest szukany.
- `match(conn) -> MatchResult(linked, ambiguous, unmatched)`: najpierw przebieg po numerze, potem po
  kwocie; w obu łączona tylko para jednoznaczna po obu stronach (faktura ma jednego kandydata i ta
  transakcja pasuje tylko do niej). Przebieg kwotowy pomija transakcje, których tekst zawiera numer
  którejkolwiek faktury tego źródła, oraz faktury i transakcje połączone w pierwszym.
  `ambiguous`/`unmatched` liczą faktury z `amount > 0`, które zostały bez płatności (z kandydatami / bez).
- `links(conn, txn_ids=None) -> dict[int, Linked]`: transakcja → `Linked(invoice_id, source, number,
  amount: Decimal, diff: Decimal, pdf: bool)`, gdzie `diff` = zapłacono − `amount` (zapłacono dodatnie).
- `choices(conn, txn_id)`: wolne faktury pasujące do niepołączonej płatności dostawcy (numer albo kwota
  w oknie), bez odrzuconych — wybór przy niejednoznacznych.
- `choose(conn, txn_id, invoice_id) -> bool` (False, gdy faktury nie ma w `choices`), status `chosen`.
- `unlink(conn, txn_id)`: kasuje powiązanie i zapisuje odrzuconą parę.
- Kategorii transakcji nie ruszamy.

**`service.py`:** po udanym imporcie w `load_invoices` osobny `try` + `ledger.transaction`:
`invoice_link.match`; błąd dopasowania nie cofa importu i nie zatrzymuje synchronizacji. Log z liczbami
(bez numerów i kwot). Wywołania `load_invoices` (sync, start) zostają.

**`web/routes_invoices.py` + `invoices.html`:** `GET /faktury?source=&status=` — tabela (`table-wrap`,
jak Transakcje) od najnowszych (`issued_on`): dostawca, numer, wystawiona, termin, kwota (pod nią brutto,
gdy różne), status po polsku (nieopłacona po terminie wyróżniona `neg`), płatność (data i kwota, różnica
gdy ≠ 0; link do `/transactions?date_from=<dzień>&date_to=<dzień>`), link „PDF” (`target="_blank"
rel="noopener"`, tylko gdy faktura ma `pdf`). Filtry dostawcy i statusu jak formularz w Transakcjach
(`live_search_attrs`, `tx-results`-podobny kontener); nieznana wartość filtra = brak filtra. Pusty stan:
jedno zdanie. Strona przez `panel.render(request, "invoices.html", …)`.

**`nav_layout.py`:** `"invoices": Tab("Faktury", "/faktury", ("invoices",))` po `recurring`.

**`routes_transactions.py` + `_txn_category.html`:** obok paragonu link „faktura” (do `/faktury/<id>/pdf`,
gdy `pdf`, inaczej do `/faktury`), przy `diff != 0` dopisek „różnica +X zł”, przycisk „to nie ta faktura”
(`hx-post …/transactions/{id}/invoice`, `{"action":"unlink"}`, `hx-confirm`). W edytorze kategorii chipy
„Pasująca faktura” z `choices` (jak paragony). Trasa `POST /transactions/{txn_id}/invoice` jak
`choose_receipt` (bez recategorize). Dane przekazać w liście (`transactions.html` `{% with %}`),
w `shown()` i w `editor()`.

**Testy** (`tests/test_invoice_link.py`, dane neutralne, zmyślone numery): numer w tytule z `-` zamiast
`/` łączy przy innej kwocie; prefiks numeru nie trafia; kwota co do grosza; kwota + 1,24 (Tauron), a dla
MPWiK nie; okno dat (przed wystawieniem i po terminie+3 nie); dwóch kandydatów = brak; jedna płatność dla
dwóch faktur = brak; odrzucona para nie wraca; `choose`/`unlink`; `amount <= 0` pomijana; wpływ i przelew
własny pomijane; ponowny `match` nic nie zmienia; ekran `/faktury` (filtry, link PDF); link i odpięcie w
Transakcjach; `Service.load_invoices` łączy po imporcie.

**Komenda testu** (w worktree, z `budget/app`): `PYTHONPATH=src BUDGET_OPTIONS_PATH=/nonexistent
/config/addons/ha-budget-app/budget/app/.venv/bin/python -m pytest -q -p no:cacheprovider
--basetemp=/dev/shm/budget-m37`; ruff i mypy z tego samego venv (cache mypy nie do `/dev/shm`).

**DONE:** pełny pytest, ruff i mypy czyste; nowe testy pokrywają listę wyżej.

**NIE RÓB:** commitów, wersji i CHANGELOG, zmian w `invoices.py`/migracji 032, prognozy ani dzwonka
(E5, E6), prawdziwych numerów faktur ani danych z księgi w testach, kasowania katalogów (`rm -rf`).

## Po workerze (ja)

claimcheck → verifier → `wt land` → próba na kopii księgi z `~/budget_dev/share/faktury` (tylko liczby)
→ zrzut `/faktury` i Transakcji z panelu dev (Playwright, konsola).

## Rollback

`git revert` commitu etapu; migracja 033 tylko dodaje tabele.
