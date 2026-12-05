# M39 E2 — push o dużym wydatku i podwójnym obciążeniu

Kontrakt: `ROADMAP_M39.md`. Kod w `budget/app/src/budget/`, testy w `budget/app/tests/`.
Bez wydania i bez zmiany wersji.

## Wykonawca (haiku-worker, potem claimcheck i verifier)

**Pliki:** `budget/config.yaml`, `budget/translations/pl.yaml`, `budget/translations/en.yaml`,
`budget/DOCS.md`, `settings.py`, `inbox.py`, `service.py`, `tests/test_alerts.py`,
`tests/test_settings.py`. Nic więcej.

### Opcja `alert_notify_service`
- `config.yaml`: w `options` `alert_notify_service: ""` po `summary_notify_service`; w `schema` ten sam
  wzorzec co `summary_notify_service`.
- `translations`: nazwa i opis (pl: „Usługa alertów o wydatkach”; „Opcjonalnie, np. notify.<osoba> — push
  o nietypowo dużym wydatku i możliwym podwójnym obciążeniu. Puste = bez pusha.”; en analogicznie).
- `settings.py`: pole `alert_notify_service: str | None = None`; dopisane do walidatorów `_check_notify`
  i `_blank_is_none`.

### `inbox.py`
Z pętli `spend_alerts` wydziel `alert_item(a: alerts.Alert, minimum: int) -> Item` (te same teksty
i link; `kind` bez zmian). `spend_alerts` woła ją dla każdego alertu. Zachowanie kart bez zmian.

### `service.py`
- Stałe: `PUSHED_KEY = "alerts_pushed"` (`kv`: `{str(txn_id): data transakcji ISO}`).
- `__init__`: `self.push_lock = asyncio.Lock()`.
- `async def push_alerts(self) -> None`:
  - bez `settings.alert_notify_service` → return, nic nie zapisuje;
  - całość pod `self.push_lock` (odświeżenia bywają równoległe);
  - `alerts.find(self.snapshot, today)`, tylko `kind` `large` i `double`; jeden push na transakcję
    (gdy ma oba rodzaje, wysyłany `double`);
  - pomija transakcje z `PUSHED_KEY`; przy zapisie usuwa wpisy z datą starszą niż
    `today - timedelta(days=alerts.CARD_DAYS)`;
  - tekst: `item = inbox.alert_item(a, alerts.min_amount(self.conn))`;
    `ha.notify(target, item.title, item.detail, data)`; `data` jak w `send_summary`
    (`clickAction`/`url` = `notifier.panel_url + item.link`, `None` bez `panel_url`);
  - po każdej udanej wysyłce od razu `db.kv_set`; `HAError` → `log.warning`, bez zapisu (ponowi
    następne odświeżenie), pozostałe alerty idą dalej.
- `refresh()`: po bloku `notifier.process`, we własnym `try/except Exception` z `log.exception`,
  `await self.push_alerts()`. Lokalna zmienna `alerts` w `refresh` zasłania moduł `alerts` —
  zmień jej nazwę na `ops`.

### `DOCS.md`
W sekcji „Powiadomienia” nowy akapit: opcja `alert_notify_service`, co wysyła push (duży wydatek,
podwójne obciążenie; nie opłaty), raz na transakcję, ponowienie tylko po nieudanej wysyłce,
po włączeniu opcji mogą przyjść alerty z ostatnich 14 dni. Tabeli encji nie ruszaj.

**Seamy testów (TDD, test najpierw):** `Service.refresh()` / `Service.push_alerts()` z `FakeHA`
(wzór `tests/test_summary.py::FakeHA` + `_with_target`; `service.now` monkeypatchowane), `load_settings`.
Księga testowa jak w istniejących testach `tests/test_alerts.py` (uwaga: fikstury `conn` i `service`
mają osobne bazy — dane wstawiaj do `service.conn`, a `alerts_since` ustaw w niej na datę sprzed
transakcji).
Przypadki: duży wydatek → jeden push z tytułem karty i `clickAction`; drugie wywołanie nic nie wysyła;
podwójne → push; opłata `fee` → brak pusha; transakcja z oboma rodzajami → jeden push (`double`);
brak opcji → brak pusha i brak `alerts_pushed`; `HAError` przy pierwszej próbie → brak zapisu, następne
wywołanie wysyła; błąd jednej wysyłki nie blokuje drugiej; dwa równoległe `push_alerts`
(`asyncio.gather`, `notify` z `await asyncio.sleep(0)`) → jeden push; wpis starszy niż okno usunięty
z `alerts_pushed`; `refresh()` przy wyjątku z `push_alerts` nie rzuca; ustawienia: pusty napis → None,
`mobile_app_x` → `SettingsError`.
Dane testowe wyłącznie neutralne i zmyślone (repo PUBLIC), np. `notify.osoba`, „Sklep Testowy”.

**Test:** w `budget/app` worktree: `BUDGET_OPTIONS_PATH=/nonexistent PYTHONPATH=src /config/addons/ha-budget-app/budget/app/.venv/bin/python -m pytest -q --basetemp=/dev/shm/m39e2 -p no:cacheprovider tests/test_alerts.py tests/test_settings.py tests/test_addon_config.py tests/test_summary.py tests/test_ha.py`,
plus `ruff check .`, `ruff format --check .`, `mypy` tym samym interpreterem (`python -m ...`).

**DONE:** opisane zachowanie pokryte testami; wymienione pliki testów, ruff i mypy zielone — z liczbą
testów z pytest.

**NIE RÓB:** migracji, zmian w `notifications.py`, `alerts.py`, `ha_client.py`, `run.sh`, wersji
i CHANGELOG, commitów, nowych opcji poza `alert_notify_service`.

## Weryfikacja po wylądowaniu (robi rodzic)
Pełny pytest plik po pliku, ruff, mypy.

## Rollback
`wt drop` przed lądowaniem; po nim `git revert`. Wyłączenie: pusta `alert_notify_service`.
