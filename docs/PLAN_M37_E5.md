# M37 E5 — nieopłacone faktury w prognozie „Do wypłaty”

Kontrakt źródła: `ROADMAP_M37.md`. Kod w `budget/app/src/budget/`, testy w `budget/app/tests/`.
Bez wydania (jedno po E6).

## Reguły

1. Do prognozy wchodzi faktura niepołączona z płatnością, ze statusem `nieoplacona` albo `czesciowo`
   i `due_amount > 0` (każde źródło, także nieznane). `w_toku` i `oplacona` nie wchodzą, sam brak
   powiązania nie wystarcza. Kwota = `due_amount`.
2. Dzień w prognozie = `max(due_on, dziś)`; bez terminu: dziś. Termin po końcu horyzontu = poza prognozą.
3. Zastępowanie szacunku serii: faktura z terminem zastępuje najbliższy (po terminie, maks.
   `schedule.MATCH_DAYS` dni) termin `expected`/`late` serii wydatkowej tego dostawcy. Także gdy sama
   faktura wypada po wypłacie. Kilka faktur może trafić w ten sam termin serii: szacunek znika raz,
   faktury liczą się wszystkie. Faktura bez terminu niczego nie zastępuje.
4. Seria dostawcy (tylko źródła z `invoice_link.VENDORS`): aktywna seria wydatkowa, której któraś
   transakcja ma powiązaną fakturę tego źródła, albo której nazwa po `fold` zawiera wzorzec dostawcy.
5. Skarbonka: gdy zastąpiona seria jest w `covered`, faktura też jest pokryta (w prognozie 0).
6. Blokady banku (`held`): faktura z `due_on <= dnia migawki salda`, która mieści się w `pending`
   pozostałym po seriach, jest „już zdjęta z salda” (w prognozie 0). Zastąpione terminy serii nie biorą
   udziału w `held`. Faktury bez terminu nie są „held”.

## Wykonawca (paczka „ryzyko”: pieniądze → sonnet-worker, potem claimcheck i verifier)

**Pliki:** `forecast.py`, `invoice_link.py`, `web/templates/_forecast.html`, `ha_publisher.py`,
`ask/sources.py`, nowy `tests/test_forecast_invoices.py` (plus ewentualne poprawki istniejących testów,
które wyliczają atrybuty encji albo fakty). Nic więcej.

- `invoice_link.py`: `unpaid(conn) -> list[Bill]` (reguła 1; `Bill(invoice_id, source, due_on: date|None,
  amount: Decimal)`, z `label`), `vendor_series(snap) / (conn, series, members) -> dict[int, str]`
  (reguła 4: id serii → źródło; `fold` ten sam co w SQL, użyj istniejącej funkcji pythonowej).
- `forecast.py`: czysta funkcja zastępowania (reguła 3: zwraca pozostałe terminy i dla faktur id
  zastąpionej serii); `project(...)` przyjmuje faktury (domyślnie pusto) oraz zbiory pokrytych i `held`;
  `Event` dostaje opcjonalne `bill` (label „Faktura <dostawca>”, `href` `/faktury`); `Projection` dostaje
  `bills` (liczone w prognozie, bez pokrytych i held, jak `outflows`) i `bills_total`. `held` obejmuje
  faktury po seriach (reguła 6) bez zmiany zachowania dla samych serii. `build` składa całość.
  Wywołania bez faktur dają wynik identyczny jak dziś. Dopisz jedno-dwa zdania w docstringu modułu.
- `_forecast.html`: w pasku równania `Faktury (n)` − suma (tylko gdy są); w wierszu osi czasu faktury
  pokrytej/held te same dopiski co dla serii (kwota z faktury); po terminie (`bill.due_on < dziś`,
  czyli `due_on < e.day`) badge `po terminie`. Istniejące klasy CSS.
- `ha_publisher.py`: atrybut `invoices_before` obok `series_out` w `forecast_at_payday`.
- `ask/sources.py` `_payday`: fakt „Faktury do zapłaty przed wypłatą” (suma), tylko gdy są; bez numerów.

**Testy** (dane neutralne, zmyślone numery): faktura nieopłacona na terminie; zaległa → dziś; bez terminu
→ dziś i nic nie zastępuje; `w_toku`/`oplacona`/`due_amount <= 0`/połączona pominięte; zastępuje szacunek
serii (po nazwie i po powiązanej transakcji); termin dalej niż `MATCH_DAYS` nie zastępuje; faktura po
wypłacie usuwa szacunek i sama nie wchodzi; dwie faktury na jeden termin; seria pokryta skarbonką;
`held`; seria innego dostawcy nietknięta; `build` na bazie; kafelek na Podsumowaniu pokazuje fakturę.

**Komenda testu** (w worktree, z `budget/app`): `PYTHONPATH=src BUDGET_OPTIONS_PATH=/nonexistent
/config/addons/ha-budget-app/budget/app/.venv/bin/python -m pytest -q -p no:cacheprovider
--basetemp=/dev/shm/budget-m37`; ruff i mypy z tego samego venv (cache mypy nie do `/dev/shm`).

**DONE:** pełny pytest, ruff i mypy czyste; nowe testy pokrywają listę wyżej.

**NIE RÓB:** commitów, wersji i CHANGELOG, migracji, dzwonka (`inbox.py`, E6), prognozy rocznej
(`year.py`), prawdziwych numerów ani danych z księgi w testach, `rm -rf`.

## Po workerze (ja)

claimcheck → verifier → `wt land` → próba na kopii księgi: dwie faktury sztucznie `nieoplacona`
(tylko w kopii w `/dev/shm`), porównanie prognozy przed/po (liczby bez numerów), zrzut kafelka.

## Rollback

`git revert` commitu etapu; bez migracji.
