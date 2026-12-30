# Plan E5 (0.88.0): „Zdrowie danych”

## Decyzje z wywiadu (2026-12-30)
- Tabela źródeł i kopie zaraz pod trzema kafelkami `/status`; pozostałe sekcje zwinięte (`<details>`).
- „Nieaktualne”: bank — ostatni udany odczyt sprzed >1 dnia (dni kalendarzowe); reszta >2 dni.
  Karta w dzwonku po >3 dniach.
- Przycisk „odśwież” przy każdym źródle; bank z nagłówkami PSU.
- Uzgodnienia: jedna linia na konto (OK / W DRODZE / ROZBIEŻNOŚĆ), szczegóły po rozwinięciu, konta
  inne niż OK rozwinięte od razu.

## Wykonawca (`sonnet-worker` — eksport danych finansowych = „ryzyko”)
Repo: `ha-budget-app`; ścieżki względem `budget/app/`. TDD (`tdd`): test, który pada, potem kod.

### 1. Nowy moduł `src/budget/health.py`
- `rows(conn, settings, now) -> list[Source]`: `key`, `label`, `last_ok` (datetime | None), `state`
  (`ok` / `stale` / `error` / `never`), `error`, `error_since`.
- Źródła (tylko te, które harmonogram faktycznie czyta — te same warunki co w `service.py`):
  bank per konto (konta obejmowane synchronizacją bieżącej sesji); notowania per indeks (WIBOR3M,
  POLSTR…, gdy są kredyty/porównania); NBP (gdy jest konto w walucie obcej); obligacje, ranking lokat,
  ranking kont (osobne wiersze); blogi RSS (gdy AI włączone i `invest_daily_calls` > 0); regulamin
  Millennium Profit (gdy jest konto oszczędnościowe); regulamin Velobanku.
- `state`: `error` — ostatnia próba nieudana; `stale` — brak błędu, `last_ok` starszy niż próg;
  `never` — brak udanego odczytu i brak błędu.
- Stempel udanego odczytu: dodać `ok_at` w stanie kv każdego źródła (`wibor`, `invest_sources`
  osobno dla trzech części, `invest_blogs`, `promo_watch`, `promo_watch_velo`); NBP dziś nie ma stanu —
  dodać klucz kv w `fx.py` (udane pobranie / błąd; „kursy świeże, nic do pobrania” też jest udane).
  Stan sprzed aktualizacji (jest `checked` bez błędu, brak `ok_at`): `last_ok = checked`.
  Bank: z istniejących danych (migawki sald / `sync_log`), bez migracji.

### 2. Dzwonek (`inbox.py`)
- Jeden provider `source_stale`: karta `source:<key>`, gdy `now - last_ok` > 3 dni, a bez `last_ok` —
  gdy `error_since` starszy niż 3 dni. Link: ekran źródła albo `/status`.
- Zastępuje `wibor_error`, `invest_source_error`, `promo_error`, `velo_error` (testy przepisać na nową
  kartę, nie kasować asercji). `velo_held`, `sync_failures` i pozostałe karty zostają. Bank, który ma
  kartę `sync_failures`, nie dostaje drugiej.
- Link karty `balance`: `/#reconcile` → `/status#reconcile`.

### 3. Strona `/status`
- Pod kafelkami: sekcja „Zdrowie danych” (źródło, ostatni udany odczyt, stan, błąd, „odśwież”) i sekcja
  „Kopie” (data najnowszego pliku `<baza>.pre-NNN` albo „brak”, „Pobierz kopię bazy”, „Eksport
  transakcji CSV”).
- `POST /status/source/refresh` (`key`): wymusza odczyt z pominięciem „raz na dobę”; bank →
  `service.sync("panel", psu=psu_from_request(request), only=<bank>)`; limit dobowy blogów zostaje;
  nieznany klucz = komunikat błędu; równoległe kliknięcie nie uruchamia drugiego odczytu. Komunikat
  po odświeżeniu mówi, czy się udało.
- Pozostałe sekcje w `<details>`; po akcji z sekcji (POST → redirect) i przy wejściu z `#id` jest
  rozwinięta.
- Ekran 390 px bez przewijania w poziomie.

### 4. Kopie
- `GET /status/backup.db`: spójna kopia `conn.backup()` do pliku tymczasowego (0600) obok bazy, odpowiedź
  jako załącznik, plik usunięty po wysłaniu i po błędzie.
- `GET /status/transactions.csv`: wszystkie transakcje; UTF-8 z BOM, separator `;`, kolumny: data,
  konto, kwota, waluta, kontrahent, opis, kategoria. Komórki tekstowe zaczynające się od
  `= + - @` TAB CR dostają `'` (formuły w arkuszu); kwoty bez zmian.
- Obie trasy tylko przez ingress (dzisiejsze middleware; test: żądanie spoza proxy = 403).
- `budget/DOCS.md`: opis sekcji i ostrzeżenie, że oba pliki zawierają dane finansowe.

### 5. Czat (`ask/sources.py`)
- Źródło „stan danych” (decyzja 24, `docs/ROADMAP.md`): stan i data ostatniego udanego odczytu każdego
  źródła. Nazwy kont/banków tylko w `label`, do modelu etykiety `[K1]`…; teksty błędów nie idą do modelu.

### Testy
`cd budget/app && PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -m pytest -q -p no:cacheprovider`;
`.venv/bin/ruff check . && .venv/bin/ruff format --check . && .venv/bin/mypy`.
Seamy: `health.rows` na bazie testowej; `inbox` (karty przed i po 3 dniach); klient HTTP panelu
(strona, refresh, oba pobrania — kopia otwiera się w `sqlite3`); `ask.sources.run` (redakcja).

### DONE
Wszystkie punkty 1–5 z testami; pytest, ruff, mypy zielone; raport z dokładną liczbą testów.

### NIE RÓB
Migracji bazy, nowych zależności, zmian w `config.yaml`, `__init__.py`, `CHANGELOG.md` (wydanie robi
rodzic), commitów, pushy, żądań do żywego add-onu; danych prawdziwych w testach (repo publiczne).

## Rollback
`git revert` commitów E5; na żywo kopia add-onu z aktualizacji (`backup=true`). Stemple `ok_at` w kv są
dodatkowe — starsza wersja je ignoruje.
