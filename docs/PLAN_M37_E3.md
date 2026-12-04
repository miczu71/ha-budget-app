# M37 E3 — magazyn faktur w Budżecie

Kontrakt źródła: `ROADMAP_M37.md`. Kod w `budget/app/src/budget/`, testy w `budget/app/tests/`.
Bez wydania (jedno po E6).

## Wykonawca (paczka „ryzyko”: migracja i pieniądze → sonnet-worker, potem claimcheck i verifier)

**Pliki:** nowe `storage/migrations/032_invoice.sql`, `invoices.py`, `web/routes_invoices.py`,
`tests/test_invoices.py`; edycje `settings.py`, `service.py`, `__main__.py`, `web/app.py`. Nic więcej.

**Migracja 032** (tylko dodaje; komentarz po polsku jak w 031): tabela `invoice`:
`id INTEGER PRIMARY KEY`, `source TEXT NOT NULL`, `number TEXT NOT NULL`, `issued_on TEXT`, `due_on TEXT`,
`amount TEXT NOT NULL`, `due_amount TEXT NOT NULL`, `gross TEXT`, `status TEXT NOT NULL`,
`period_from TEXT`, `period_to TEXT`, `pdf TEXT`, `first_seen TEXT NOT NULL`, `updated_at TEXT NOT NULL`,
`UNIQUE (source, number)`. Kwoty to Decimal jako tekst (`money.fmt`), daty ISO.

**`settings.py`:** właściwość `invoices_dir` = `share_dir / "faktury"` obok `lidl_receipts_path`.

**`invoices.py`:**
- `Invoice` (frozen dataclass, pola jak kolumny bez `id`/znaczników).
- `load(root: Path) -> list[Invoice]`: dla każdego podkatalogu `root` o nazwie `[a-z0-9_-]+` czyta
  `faktury.json`; `source` = nazwa katalogu (nie pole `zrodlo`). Brak katalogu/pliku → cicho nic; zły JSON
  albo zły kształt → `log.warning` i źródło pominięte, pozostałe wczytane. Mapowanie: `numer`→number
  (niepusty str), `data_wystawienia`→issued_on, `termin_platnosci`→due_on, `kwota`→amount, `do_zaplaty`→
  due_amount (oba wymagane, `money.parse(str(v))`), `brutto`→gross, `status` ∈ oplacona|nieoplacona|
  czesciowo|w_toku, `okres_od`/`okres_do`, `pdf`. Daty opcjonalne: brak/null/błędna → None. `pdf` tylko gdy
  pasuje do `[A-Za-z0-9_-][A-Za-z0-9._-]*\.pdf` (inaczej None). Pozycja bez numeru, kwot lub ze złym statusem
  jest pomijana (jeden `log.warning` z liczbą, bez numerów i kwot).
- `store(conn, invoices) -> StoreResult(added, updated)`: upsert po (source, number). Nigdy nie kasuje.
  `first_seen` bez zmian przy aktualizacji; `updated_at` zmienia się tylko, gdy zmieniło się któreś pole.
  Brak `pdf` w nowym rekordzie nie czyści zapisanego. Transakcję otwiera wołający. Czas: `db.now_iso()`.
- `pdf_path(conn, root, invoice_id) -> Path | None`: None gdy brak rekordu/`pdf`, nazwa nie pasuje do wzorca,
  `resolve()` wychodzi poza `(root / source).resolve()` (także symlink), albo nie jest plikiem.

**`service.py`:** `load_invoices()` wzorem `link_lidl` (`ledger.transaction`, `except Exception` →
`log.exception`, zwraca None; `log.info` z liczbami tylko gdy coś wczytano). Wołane w `sync` obok `link_lidl()`.
**`__main__.py`:** `service.load_invoices()` obok startowego `service.link_lidl()`.

**`web/routes_invoices.py`** + rejestracja w `web/app.py`: `GET /faktury/{invoice_id:int}/pdf` →
`FileResponse(media_type="application/pdf", filename=<nazwa>, content_disposition_type="inline")`, inaczej 404.

**Seamy testów** (`test_invoices.py`; `tmp_path`, neutralne numery typu `F/TEST/1/26`, żadnych prawdziwych):
`load` (dwa źródła; brak katalogu; zły JSON jednego źródła; pozycje wadliwe; nazwy pdf z `../`);
`store` (dodanie, ponowny import bez zmian nie rusza `updated_at`, zmiana statusu, zniknięcie z pliku nie
kasuje, brak pdf nie czyści); `Service.load_invoices` (z `Settings.share_dir`); trasa przez klienta ASGI jak
w `test_web.py` (200 + typ, 404 dla braku id/pliku, symlinku poza katalog i podmienionej w bazie nazwy;
spoza Ingress 403 zapewnia middleware). TDD: test przed kodem, po jednym wycinku.

**Test:** `cd <WORKTREE>/budget/app && export PATH=$HOME/.local/bin:$PATH && BUDGET_OPTIONS_PATH=/nonexistent uv run --extra dev python -m pytest -q -p no:cacheprovider --basetemp=/dev/shm/budget-e3`
(jeśli extra `dev` nie istnieje — użyj `/config/addons/ha-budget-app/budget/app/.venv/bin/python` z `PYTHONPATH=src`),
oraz `ruff check .`, `ruff format --check .`, `mypy`.

**DONE:** nowe testy przechodzą, cały zestaw bez porażek, ruff i mypy czyste, `git status` pokazuje tylko
wymienione 8 plików.

**NIE RÓB:** bumpa wersji, CHANGELOG, commitów, ekranu listy/nawigacji/szablonów (E4), dopasowania do
transakcji (E4), prognozy i dzwonka (E5/E6), zmian w `config.yaml`, prawdziwych danych w testach.
