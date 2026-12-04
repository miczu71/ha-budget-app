# M38 E4 — archiwum faktur: wyszukiwarka i pozycje

Kontrakt i decyzje: `ROADMAP_M38.md` (sekcje „Uwagi E1–E3” nadrzędne nad opisem etapów). Kod
w `budget/app/src/budget/`, testy w `budget/app/tests/`. Bez wydania i bez zmiany wersji.

## Wykonawca (haiku-worker, potem claimcheck i verifier)

**Pliki:** `web/routes_invoices.py`, `web/templates/invoices.html`, `web/static/app.css` (tylko blok
`/* faktury */`), `inbox.py` (tylko tytuł w `invoice_stale`), `tests/test_invoices_archive.py` (nowy),
`tests/test_inbox_invoices.py`. Nic więcej.

**Wyszukiwarka** na `/faktury`:
- parametr `q`; pole z makra `search_input(f.q, "sprzedawca, numer, pozycja")` z `_macros.html`, w istniejącym
  formularzu (ma już `live_search_attrs`; przycisk „Filtruj” zastępuje przycisk z makra);
- filtrowanie w Pythonie: `search_words(q)` + `matches_all` z `budget.normalize`; tekst = `fold` z: sprzedawca,
  etykieta źródła, numer, nazwy pozycji. Wszystkie słowa muszą wystąpić, bez znaczenia wielkość liter
  i polskie znaki. Łączy się z filtrami źródła i statusu;
- pozycje z tabeli `invoice_item` czytane jednym zapytaniem (kolejność `position`), nie raz na fakturę;
- licznik: przy niepustym `q` „N z M · wyczyść” (M = liczba po filtrach źródła i statusu), bez `q` jak dotąd;
  „wyczyść” i „wyczyść filtry” prowadzą na `/faktury`; pusty wynik przy samym `q` pokazuje
  „Żadna faktura nie pasuje do filtrów.”, nie „Brak faktur.”;
- etykieta selecta źródła: „Źródło” (opcja pusta „wszystkie”) zamiast „Dostawca”/„wszyscy”. Nagłówek kolumny
  w tabeli zostaje „Dostawca”.

**Pozycje w szczegółach:** nowa kolumna „Pozycje” przed „Plik”, komórka `td.inv-items`. Gdy faktura ma pozycje:
`<details class="offer-more">` z `summary` „N pozycji” (odmiana filtrem `plural`: „pozycja”, „pozycje”,
„pozycji”) i listą `nazwa — kwota` (kwota filtrem `money` w walucie faktury). `open`, gdy któreś słowo `q`
występuje w nazwach pozycji. Bez pozycji komórka całkiem pusta (bez białych znaków).
CSS na ≤640 px: `.inv-items` na całą szerokość pod płatnością i plikiem (`grid-area: 6 / 1 / auto / span 2`),
`td.inv-items:empty { display: none }`; długie nazwy łamią się (`overflow-wrap: anywhere`), bez poziomego
przewijania. Na szerokim ekranie kolumna nie może rozpychać tabeli (nazwy się zawijają).

**Waluta nieznana** (`currency == ""`): pod kwotą mały dopisek „waluta nieznana” (`muted small`, jak „brutto”).
Dotyczy tylko komórki kwoty.

**Karta w dzwonku** (`inbox.invoice_stale`): dla źródła `invoice_link.MAIL` tytuł zaczyna się
„Faktury z poczty:” (mała litera); dla pozostałych bez zmian.

**Seamy testów (TDD):** trasa `GET /faktury` przez fiksturę klienta jak w `tests/test_invoice_link.py`
(zapis pliku źródła + `service.load_invoices()`); tytuł karty w `tests/test_inbox_invoices.py`. Przypadki:
szukanie po sprzedawcy, numerze i nazwie pozycji; polskie znaki i wielkość liter; dwa słowa (jedno ze
sprzedawcy, drugie z pozycji); brak trafień; `q` razem z `source`; licznik „N z M”; pozycje widoczne,
`open` tylko przy trafieniu w pozycję; nazwa pozycji z `<script>` wychodzi z escapowaniem; waluta nieznana;
tytuł karty dla `poczta` i bez zmian dla innych źródeł. Dane testowe wyłącznie neutralne i zmyślone
(repo PUBLIC): nazwy typu „Testex”, bez realnych sprzedawców i NIP-ów.

**Test:** w `budget/app` worktree: `BUDGET_OPTIONS_PATH=/nonexistent PYTHONPATH=src /config/addons/ha-budget-app/budget/app/.venv/bin/python -m pytest -q --basetemp=/dev/shm/m38e4 -p no:cacheprovider`,
plus ruff check, ruff format --check i mypy tym samym interpreterem.

**DONE:** opisane zachowanie pokryte testami; cała paczka testów, ruff i mypy zielone — z liczbą testów z pytest.

**NIE RÓB:** migracji, zmian w `invoices.py`, `invoice_link.py`, `forecast.py`, zmian wersji i CHANGELOG,
commitów, nowych klas CSS poza `inv-items`.

## Weryfikacja po wylądowaniu (robi rodzic)
Panel dev na świeżej kopii księgi i aktualnym `/share/faktury/poczta`: `/faktury` z filtrem „Z poczty”
i wyszukiwaniem, 390 px bez poziomego przewijania (pomiar `scrollWidth`).

## Rollback
`wt drop` przed lądowaniem; po nim `git revert`. Bez migracji.
