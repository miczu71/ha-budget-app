# M37 E1 — eksport faktur Tauron z pv_roi do /share

Kontrakt źródła i wyniki E0: `ROADMAP_M37.md`. Repo: pv_roi_tracker (kod w `pv_roi_tracker/pv_roi_tracker/`,
testy w `pv_roi_tracker/tests/`). Baza testów 2026-12-04: 1662 passed, 23 skipped.

## Wykonawca

**Pliki:** nowy `pv_roi_tracker/pv_roi_tracker/invoice_feed.py`, nowy `pv_roi_tracker/tests/test_invoice_feed.py`,
edycja `pv_roi_tracker/pv_roi_tracker/main.py`. Nic więcej.

**Zmiana — `invoice_feed.py`** (docstring i komentarze po polsku, jak repo; identyfikatory po angielsku):

- `save_documents(docs, path)` / `load_documents(path) -> list[EbokDocument]`: snapshot listy dokumentów
  eBOK w JSON (zapis atomowy; `date` ↔ ISO). Brak pliku lub zły JSON → `[]`. Pusta `docs` nie nadpisuje.
- `export(docs, records, payment_state, feed_dir, fetch_pdf=None, max_downloads=15) -> dict`
  (zwraca liczniki: `invoices`, `pdf_copied`, `pdf_downloaded`, `pdf_failed`, `pdf_pending`).
  `records` = wartości `invoice_store.load(...)`. Pusta `docs` → nic nie zapisuje.
- Pozycja w `faktury`: `numer` = sygnatura; `data_wystawienia` ISO z `issued_on` (`DD.MM.YYYY`, błędne → null);
  `termin_platnosci` ISO lub null; `kwota`; `brutto` tylko gdy różne od `kwota`; `do_zaplaty`; `status`
  (`oplacona` | `nieoplacona`); `okres_od`/`okres_do` ISO z `billing_period_raw` (`DD.MM.YYYY - DD.MM.YYYY`,
  `DD/MM/YYYY do DD/MM/YYYY`), pomijane gdy brak; `pdf` = nazwa pliku tylko gdy plik istnieje w `feed_dir`.
- Rekordy dokumentu: dopasowanie po `ebok_client.normalize_signature(invoice_number)` **lub** sygnaturze
  z nazwy pliku (`invoice_store._doc_signature(filename)`).
- Kwota przelewu: gdy `brutto > 0` i któryś rekord `doc_type == 'rozliczeniowa'` spełnia
  `abs(amount_due_pln + deposit_used_pln - brutto) < 0.02` → `kwota = amount_due_pln`; jeśli żaden
  pojedynczy, to samo dla sumy po wszystkich takich rekordach; inaczej `kwota = brutto`. `brutto <= 0`
  → `kwota = brutto`. Brak `amount_gross_pln` (None) → dokument pominięty. Zaokrąglenie do 2 miejsc.
- Opłacona: `doc.paid` lub `payment_state[sygnatura]['paid']`, lub `kwota <= 0`. `do_zaplaty` = 0 gdy
  opłacona, inaczej `kwota`.
- PDF: nazwa `normalize_signature(sygnatura) + '.pdf'`. Gdy brak w `feed_dir` (lub pusty): kopia z
  `record['pdf_path']` pasującego rekordu (jeśli plik istnieje), inaczej `fetch_pdf(doc)` gdy `fetch_pdf`
  i `doc.pdf_url`, najwyżej `max_downloads` prób na przebieg (reszta w `pdf_pending`). Błąd jednego PDF
  loguje się (`logger.warning`, bez URL) i nie przerywa; `EbokLoginBlocked` propaguje. Zapis PDF atomowy.
- `faktury.json`: `{"zrodlo": "tauron", "wygenerowano": <ISO>, "faktury": [...]}`, sortowane po
  `data_wystawienia` malejąco, `ensure_ascii=False`, zapis `.tmp` + rename, katalog tworzony.

**Zmiana — `main.py`:**

- stałe obok `EBOK_PAYMENT_STATE_PATH`: `EBOK_DOCUMENTS_PATH` (env, domyślnie `/data/ebok_documents.json`),
  `INVOICE_FEED_DIR` (env, domyślnie `/share/faktury/tauron`).
- funkcja modułowa `_export_invoice_feed(docs=None, client=None)`: `docs is None` → `load_documents`;
  inaczej `save_documents`. `fetch_pdf` = `client.download_pdf_any_mode` na `doc.pdf_url`, gdy jest client.
  Wynik/błąd przez `_record_job('invoice_feed', ok, detail)`; łapie wszystko poza `EbokLoginBlocked`.
  Gdy nie ma żadnych dokumentów, kończy się bez `_record_job`.
- `_ebok_run`: po udanym `body(...)` wywołać `_export_invoice_feed(docs, client)` i zwrócić wynik `body`
  (blokada logowania ma trafić do istniejącej obsługi `EbokLoginBlocked`).
- `_export_invoice_feed()` bez argumentów na końcu `_invoice_reconcile` (callback uploadu/reparse),
  `_invoice_remove` i `_invoice_train`, oraz przy starcie obok `_backup_data()`.
  Uwaga: `_invoice_reconcile` woła się też wewnątrz `ebok_sync` — to nie szkodzi.
- `EBOK_DOCUMENTS_PATH` dopisać do listy w `_backup_data`.

**Seamy testów** (`test_invoice_feed.py`, tylko `tmp_path`, neutralne dane np. sygnatury `T/K1/XX000000/0001/26`):
roundtrip snapshotu; kwota po depozycie (pojedynczy rekord, suma rekordów, niezgodność → brutto); ujemne
i zerowe → `do_zaplaty 0`; opłacona z `payment_state`; PDF skopiowany z rekordu, pobrany przez `fetch_pdf`,
limit `max_downloads`, błąd jednego nie przerywa, `EbokLoginBlocked` propaguje; istniejący PDF nie jest
pobierany ponownie; pusta lista nie nadpisuje feedu.

**Test:** `cd <WORKTREE>/pv_roi_tracker && uv run --with pytest --with-requirements requirements.txt python -m pytest -q -p no:cacheprovider --basetemp=/dev/shm/pvroi-e1`

**DONE:** nowe testy przechodzą, cały zestaw bez porażek (≥1662 passed), `git status` pokazuje tylko 3 pliki.

**NIE RÓB:** bumpa wersji, CHANGELOG, commitów, zmian w `web.py`/`static/`/`config.yaml`, prawdziwych numerów
faktur w testach, wywołań sieciowych.
