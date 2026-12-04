# M38 E2 — kontrakt i import faktur z poczty w Budżecie

Kontrakt i decyzje: `ROADMAP_M38.md` (sekcja „Uwagi E1” nadrzędna). Kod w `budget/app/src/budget/`, testy
w `budget/app/tests/`. Bez wydania i bez zmiany wersji (jedno wydanie po E4).

## Wykonawca (paczka „ryzyko”: migracja i pieniądze → sonnet-worker, potem claimcheck i verifier)

**Pliki:** nowe `storage/migrations/035_invoice_seller.sql`; edycje `invoices.py`, `invoice_link.py`,
`web/templates/invoices.html`, `tests/test_invoices.py`, `tests/test_invoice_link.py`,
`tests/test_sessions.py` oraz wpis w `budget/CHANGELOG.md` tylko, jeśli ma już sekcję niewydanych zmian.
Nic więcej.

**Migracja 035** (tylko dodaje; komentarz po polsku jak w 032):
- `invoice`: `seller TEXT`, `seller_nip TEXT`, `currency TEXT NOT NULL DEFAULT 'PLN'`,
  `needs_review INTEGER NOT NULL DEFAULT 0`;
- tabela `invoice_item`: `invoice_id INTEGER NOT NULL REFERENCES invoice (id) ON DELETE CASCADE`,
  `position INTEGER NOT NULL`, `name TEXT NOT NULL`, `amount TEXT NOT NULL`,
  `PRIMARY KEY (invoice_id, position)`.

**`invoices.py`** — nowe opcjonalne pola pozycji w `faktury.json`:
`sprzedawca` → `seller`, `nip` → `seller_nip` (tekst po `strip`; pusty albo nie-tekst → None);
`waluta` → `currency`: brak klucza → `"PLN"` (stare źródła), trzy litery A–Z → ta waluta, cokolwiek innego
(też pusty tekst) → `""` (nieznana — nie wolno zgadywać złotych);
`do_sprawdzenia` → `needs_review` (`True` tylko dla JSON-owego `true`; w bazie 1/0);
`pozycje: [{"nazwa", "kwota"}]` → `Invoice.items: tuple[Item, ...]` (`Item(name, amount: Decimal)`); wadliwa
pozycja (bez nazwy albo kwoty) jest pomijana i nie czyni pliku niekompletnym; nie-lista → pusto.
`store`: `items` nie jest kolumną `invoice`; zapis do `invoice_item` w kolejności z pliku. Zmiana samych
pozycji liczy faktura jako zaktualizowaną i zmienia `updated_at`; bez zmian nic się nie zapisuje
(idempotentne). Lista pozycji idzie za plikiem (pusta w pliku = pusta w bazie). Transakcję nadal otwiera
wołający.

**`invoice_link.py`:** `label("poczta")` → `"Z poczty"` (bez dodawania `poczta` do `VENDORS`; dopasowanie to E3).
`unpaid` pomija faktury w walucie innej niż `PLN` (nie mogą trafić do prognozy ani kart jako złote).

**`invoices.html`:** w komórce dostawcy nazwa `i.seller`, gdy jest (inaczej etykieta źródła jak dotąd);
kwota i brutto w `money(i.currency)` zamiast `money("PLN")` (płatność z banku zostaje w PLN); różnicy
płatność−faktura nie pokazujemy, gdy `i.currency != "PLN"`; gdy `i.needs_review`, pod statusem
`<br><span class="muted small">do sprawdzenia</span>`. Nazwa sprzedawcy (także bardzo rozwlekła) nie może rozpychać karty na
390 px (istniejące klasy; CSS tylko, gdy test lub układ tego wymaga — wtedy zgłoś, nie edytuj).

**`tests/test_sessions.py`:** `test_legacy_database_is_migrated_without_loss` cofa schemat do 28 — dopisz
cofnięcie 035 (DROP COLUMN czterech kolumn), żeby ponowna migracja przeszła.

**Seamy testów (TDD):** `invoices.load` na plikach w `tmp_path`; `invoices.store` na bazie w pamięci;
`invoice_link.label`/`unpaid`; trasa `GET /faktury` przez istniejącą fiksturę aplikacji. Przypadki: pełne
nowe pola; stare źródło bez nich (PLN, brak sprzedawcy, 0, bez pozycji); waluta `""`, `"eur"`→`"EUR"`,
`"złote"`→`""`; wadliwe pozycje; drugi `store` tych samych danych nic nie zmienia; zmiana tylko pozycji;
EUR na ekranie bez `zł` przy kwocie; nieopłacona w EUR poza `unpaid`.
Dane testowe wyłącznie neutralne (repo PUBLIC), bez realnych sprzedawców i NIP-ów.

**Test:** w `budget/app`: `BUDGET_OPTIONS_PATH=/nonexistent /config/addons/ha-budget-app/budget/app/.venv/bin/python -m pytest -q --basetemp=/dev/shm/m38e2`
(w worktree upewnij się, że importuje się kod z worktree: `PYTHONPATH=src`), plus ruff check, ruff format
--check i mypy tym samym interpreterem.

**DONE:** migracja 035 stosuje się na świeżej i istniejącej bazie; nowe pola i pozycje są w bazie po imporcie;
stare źródła zachowują się jak dotąd; cała paczka testów, ruff i mypy zielone — z liczbą testów z pytest.

**NIE RÓB:** dopasowania `poczta` do płatności (E3), wyszukiwarki i filtrów (E4), zmian wersji, commitów,
edycji migracji 032–034, `forecast.py`, `inbox.py`.

## Rollback
`wt drop` przed lądowaniem; po nim `git revert`. Migracja tylko dodaje.
