# M39 E4 — opłaty bankowe w Wydatkach

Kontrakt: `ROADMAP_M39.md`. Kod w `budget/app/src/budget/`, testy w `budget/app/tests/`.
Bez wydania i bez zmiany wersji.

## Wykonawca (haiku-worker, potem claimcheck i verifier)

**Pliki:** `budget/app/src/budget/spending.py`, `budget/app/src/budget/web/routes_spending.py`,
`budget/app/src/budget/web/templates/spending.html`, `budget/app/tests/test_fees.py` (nowy),
`budget/DOCS.md`. Nic więcej.

### `spending.py`
- Dataclass (frozen) `Fee`: `day: date`, `label: str`, `amount: Decimal` (dodatnia = zapłacono,
  ujemna = zwrot opłaty).
- Dataclass (frozen) `Fees`: `year: int`, `through: date` (ostatni dzień okresu, włącznie),
  `total: Decimal`, `prev_total: Decimal | None`, `history_since: date | None`,
  `items: list[Fee]` (od najnowszej; przy tym samym dniu większe `id` pierwsze).
- Funkcja `fees(conn, year: int, today: date) -> Fees`:
  - źródło: `_rows(conn, start, end, details=True)` (te same filtry co reszta ekranu), tylko
    `r["kind"] == Kind.FEE.value` i `r["currency"] == BASE_CURRENCY`; wiersze jednej transakcji
    (podział, to samo `id`) sumują się w jedną pozycję;
  - okres: od 1 stycznia `year` do `through = min(today, 31.12.year)` włącznie; poprzedni: od
    1 stycznia `year-1` do tego samego dnia i miesiąca w `year-1` włącznie (29.02 → 28.02);
  - `total` = suma `-amount` (netto: zwrot zmniejsza);
  - historia: najwcześniejsza data (`coalesce(tx_date, booking_date)`) transakcji liczonych w
    budżecie, bez filtra typu (np. `min` po `_rows(conn, None, None, details=True)` albo osobnym
    zapytaniem z tymi samymi warunkami). Gdy brak transakcji albo najwcześniejsza jest po końcu
    poprzedniego okresu → `prev_total = None`, `history_since = None`. Gdy najwcześniejsza jest
    po 1 stycznia `year-1` (ale w poprzednim okresie) → `prev_total` policzone,
    `history_since` = ta data. Inaczej `history_since = None`;
  - `label`: `merchant`, inaczej `description`, inaczej `counterparty_name`, inaczej „bez nazwy”.

### `routes_spending.py`
- `fees=spending.fees(panel.conn, start.year, today)` w `panel.render` (rok oglądanego miesiąca).

### `spending.html`
- Nowa karta na końcu bloku `content`: `<section class="card" id="oplaty">`,
  `<h2>Opłaty bankowe {{ fees.year }}</h2>`.
- `<div class="big">{{ fees.total | money("PLN") }}</div>`.
- Pod kwotą akapit `small muted` „od 01.01 do dd.mm” (z `fees.through`), a gdy `prev_total` nie jest
  None: „ · w tym samym okresie {rok-1}: {kwota} ·” oraz różnica `total - prev_total` w znaczniku
  `<span class="delta up|down">` (`up` gdy więcej, `down` gdy mniej, ze znakiem `+` dla dodatniej,
  jak makro `delta` w tym pliku); różnica zero → tekst „bez zmian”. Gdy `prev_total` None:
  „ · brak historii za {rok-1}”. Gdy `history_since`: „ (historia od dd.mm.rrrr)”.
- Gdy są pozycje: `<details class="small"><summary>lista opłat ({{ n }})</summary>` z
  `<ul class="series-txns">`, wiersz jak w `recurring.html`: data (`isoformat() | pldate`), nazwa
  (`[:60]`), kwota w `<span class="cat-amount">` ze znakiem jak w księdze (opłata ujemna:
  `-f.amount | money("PLN")`). Nazwa jest linkiem nie musi być.
- Brak pozycji: `<p class="muted">brak opłat w {{ fees.year }}</p>`.
- Bez nowego CSS i bez JS.

### `DOCS.md`
W akapicie „**Wydatki** pokazują…” dopisz jedno–dwa zdania: na dole karta „Opłaty bankowe” z sumą
za rok oglądanego miesiąca, porównaniem z tym samym okresem poprzedniego roku i rozwijaną listą;
zwrot opłaty zmniejsza sumę.

**Seamy testów (TDD, test najpierw):** `spending.fees(conn, year, today)` oraz strona `/spending`
(wzór klienta i fikstur: `tests/test_web_categorize.py` / `tests/test_web_recurring.py`); fikstura
`conn` i `add` z `tests/test_categorize_engine.py` (opłata: `kind="fee"`).
Przypadki: suma i kolejność listy; zwrot opłaty zmniejsza sumę; inny typ, inna waluta,
`transfer_group` i konto poza budżetem pomijane; poprzedni rok obcięty do tego samego dnia
(opłata dzień później nie wchodzi); rok miniony = pełny rok vs pełny rok; `today` = 29.02;
brak historii → `prev_total is None`; historia od środka poprzedniego roku → `history_since`;
transakcja z podziałem (`txn_split`, wzór w `tests/test_split.py`) liczy się raz; strona
pokazuje kartę z listą oraz „brak opłat”.
Dane testowe wyłącznie neutralne i zmyślone (repo PUBLIC).

**Test:** w `budget/app` worktree: `BUDGET_OPTIONS_PATH=/nonexistent PYTHONPATH=src /config/addons/ha-budget-app/budget/app/.venv/bin/python -m pytest -q --basetemp=/dev/shm/m39e4 -p no:cacheprovider tests/test_fees.py tests/test_spending.py tests/test_web_categorize.py tests/test_web_charts.py tests/test_split.py`,
plus `ruff check .`, `ruff format --check .`, `mypy` tym samym interpreterem (`python -m ...`).

**DONE:** opisane zachowanie pokryte testami; wymienione pliki testów, ruff i mypy zielone — z liczbą
testów z pytest.

**NIE RÓB:** migracji, kafelka na pulpicie, zmian w `app.css`, `base.html`, `alerts.py`, `inbox.py`,
`kinds.py`, wersji i CHANGELOG, commitów, nowych opcji.

## Weryfikacja po wylądowaniu (robi rodzic)
Pełny pytest plik po pliku, ruff, mypy; zrzuty `/spending` 390 px i desktop na kopii księgi dev
(`impeccable`), konsola przeglądarki.

## Rollback
`wt drop` przed lądowaniem; po nim `git revert`.
