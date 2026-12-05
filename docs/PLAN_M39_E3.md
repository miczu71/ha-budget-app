# M39 E3 — przed odnowieniem

Kontrakt: `ROADMAP_M39.md`. Kod w `budget/app/src/budget/`, testy w `budget/app/tests/`.
Bez wydania i bez zmiany wersji.

## Wykonawca (haiku-worker, potem claimcheck i verifier)

**Pliki:** `budget/app/src/budget/inbox.py`, `budget/app/tests/test_renewals.py` (nowy),
`budget/DOCS.md`. Nic więcej.

### `inbox.py`
- Stała `RENEWAL_DAYS = 30`.
- Dostawca `renewals`, w `PROVIDERS` zaraz po `series_changes`.
- Serie: `series.all_series(conn, ("active",))`, tylko `cadence == "Y"` i `direction == "out"`.
- Termin: `piggy.next_due(ctx.snap, s, ctx.today)`; potem ręczne przestawienie
  `schedule.overrides_from_db(conn).get((s.id, f"{due:%Y-%m}"), due)`.
- Brak karty gdy: brak terminu (seria bez płatności); termin przed dziś albo dalej niż
  `RENEWAL_DAYS` dni (granica 30 włącznie); któraś płatność serii (`ctx.snap.members()`) leży do
  `schedule.MATCH_DAYS` dni od terminu (ten termin już zapłacony).
- Karta: `Item(f"renewal:{s.id}", f"Przed odnowieniem: {s.name} ({due:%d.%m.%Y})", 1,
  "/recurring", "info", detail)`. Tytuł bez kwoty.
- `detail`: `"Termin {summary.when(dni)}. Ostatnio {money.pl(kwota, 'PLN')}"`, gdzie kwota =
  `abs` ostatniej płatności serii. R/r tylko gdy istnieje wcześniejsza płatność co najmniej
  270 dni przed ostatnią (bierz najpóźniejszą taką): po kwocie
  `" — {znak}{money.pl(|różnica|, 'PLN')} ({znak}{procent}%) r/r."`, znak `+` albo `−` (U+2212),
  procent zaokrąglony do całości (ROUND_HALF_UP) od kwoty wcześniejszej; różnica zero →
  `" — bez zmian r/r."`; bez wcześniejszej płatności samo `"."`.
- Bez pusha, bez zmian w `alerts.py` i `service.py`.

### `DOCS.md`
W sekcji „Dzwonek — do decyzji” jedno zdanie w stylu sekcji: 30 dni przed terminem każdej aktywnej
rocznej płatności cyklicznej (wydatek) pojawia się karta z ostatnią kwotą i zmianą r/r; bez pusha.

**Seamy testów (TDD, test najpierw):** `inbox.renewals(conn, inbox.Context(now, Snapshot(conn)),
inbox.BalanceMemo())` i `inbox.items(...)` (rejestracja); wzór księgi i zakładania serii:
`tests/test_alerts.py` (`S.insert`), fikstura `conn` i `add` z `tests/test_categorize_engine.py`.
Przypadki: termin za 30 dni → karta, za 31 → brak; termin dziś → karta; po terminie bez płatności →
brak; zapłacone przed terminem (do 15 dni) → brak; jedna płatność → bez r/r; dwie → r/r w górę,
w dół, bez zmian; dwie płatności w tym samym cyklu (np. 10 dni odstępu) nie dają r/r; seria
miesięczna, wpływ roczny i seria nieaktywna → brak; ręczne przestawienie terminu
(`schedule.set_override`) zmienia tytuł; karta widoczna w `inbox.items`.
Dane testowe wyłącznie neutralne i zmyślone (repo PUBLIC).

**Test:** w `budget/app` worktree: `BUDGET_OPTIONS_PATH=/nonexistent PYTHONPATH=src /config/addons/ha-budget-app/budget/app/.venv/bin/python -m pytest -q --basetemp=/dev/shm/m39e3 -p no:cacheprovider tests/test_renewals.py tests/test_alerts.py tests/test_inbox_invoices.py tests/test_web_recurring.py`,
plus `ruff check .`, `ruff format --check .`, `mypy` tym samym interpreterem (`python -m ...`).

**DONE:** opisane zachowanie pokryte testami; wymienione pliki testów, ruff i mypy zielone — z liczbą
testów z pytest.

**NIE RÓB:** migracji, zmian w `piggy.py`, `schedule.py`, `alerts.py`, `service.py`, szablonach,
wersji i CHANGELOG, commitów, nowych opcji.

## Weryfikacja po wylądowaniu (robi rodzic)
Pełny pytest plik po pliku, ruff, mypy; liczba kart odnowień na kopii księgi dev (tylko liczby).

## Rollback
`wt drop` przed lądowaniem; po nim `git revert`.
