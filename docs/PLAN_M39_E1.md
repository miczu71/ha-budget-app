# M39 E1 — wykrywanie i karty w dzwonku

Kontrakt: `ROADMAP_M39.md`, progi: `POMIAR_M39.md`. Kod w `budget/app/src/budget/`, testy
w `budget/app/tests/`. Bez wydania i bez zmiany wersji.

## Wykonawca (haiku-worker, potem claimcheck i verifier)

**Pliki:** `alerts.py` (nowy), `inbox.py` (dostawca i wpis w `PROVIDERS`), `web/routes_inbox.py`,
`web/templates/inbox.html`, `tests/test_alerts.py` (nowy). Nic więcej.

### `budget/alerts.py`
Stałe: `SINCE_KEY = "alerts_since"`, `MIN_KEY = "alert_large_min"`, `DEFAULT_MIN = 500` (zł),
`MAX_MIN = 1_000_000`, `CARD_DAYS = 14`, `BASE_DAYS = 365`, `MERCHANT_BASE = 5`, `CATEGORY_BASE = 10`,
`DOUBLE_DAYS = 1`, `DOUBLE_MIN = Decimal("20")`.

- `since(conn, today) -> date`: data włączenia z `kv` (ISO); gdy brak, zapisuje `today` i je zwraca.
- `min_amount(conn) -> int` / `set_min_amount(conn, value: int)`: `kv`, domyślnie `DEFAULT_MIN`.
- `@dataclass(frozen=True) class Alert`: `kind: Literal["large", "double", "fee"]`,
  `txn: series.Candidate`, `usual: Decimal | None = None` (p95 bazy; tylko `large`),
  `other_day: date | None = None` (dzień wcześniejszej transakcji; tylko `double`).
- `find(snap: Snapshot, today: date) -> list[Alert]`.

Dane: `snap.candidates()` (to już zaksięgowane, bez przelewów własnych, PLN, konta w budżecie, rosnąco
po dacie), tylko `amount < 0`. **Świeże** = `txn.day >= max(since(...), today - timedelta(days=CARD_DAYS - 1))`
i `txn.day <= today`.

- `fee`: świeża transakcja z `facts.kind == Kind.FEE`.
- Populacja dla `large` i `double`: wydatki bez członków aktywnych serii (`snap.members()`), bez
  `snap.piggy_ids()`, `snap.savings_ids()` i bez `facts.kind` w {FEE, LOAN, CARD_REPAYMENT, INTEREST}.
  Sprzedawca = `fold(t.merchant or t.description)` (`budget.normalize.fold`); pusty klucz nie tworzy
  bazy sprzedawcy ani pary.
- `large`: świeża, kwota (dodatnia) `>= min_amount`. Baza = kwoty z populacji o dniu w
  `[t.day - 365 dni, t.day)` (ściśle wcześniej): u tego sprzedawcy, gdy jest ich >= 5; inaczej w tej
  `category_id` (nie None), gdy >= 10; inaczej brak bazy → alert z samego progu (`usual=None`).
  Z bazą: alert tylko, gdy kwota **ściśle większa** niż p95 = `sorted(v)[(95 * (len(v) - 1) + 99) // 100]`.
- `double`: świeża, kwota >= 20, `facts.kind != Kind.CASH`, a w populacji jest wcześniejsza (po kolejności
  `(day, id)`) transakcja o tym samym sprzedawcy, `facts.account_id` i kwocie, najwyżej 1 dzień wcześniej.
  Alert dotyczy późniejszej; `other_day` = dzień wcześniejszej. Wcześniejsza nie musi być świeża.
- Pusty wynik świeżych → zwróć `[]` bez liczenia `savings_ids` (kosztowne).

### `inbox.py`
Dostawca `spend_alerts(conn, ctx, memo)` po `invoice_stale` w `PROVIDERS`; używa
`alerts.find(ctx.snap, ctx.today)`. Karta na alert: `kind=f"alert_{a.kind}:{a.txn.id}"`, `count=1`,
nazwa = `a.txn.merchant or a.txn.description or "bez nazwy"`, kwota `money.pl(abs(a.txn.amount), "PLN")`.

| kind | title | severity | detail |
|---|---|---|---|
| large | `Duży wydatek: {nazwa}, {kwota} ({dd.mm})` | warn | z `usual`: `Zwykle do {summary.zl(usual)} (95% wcześniejszych płatności).` bez: `Powyżej progu {summary.zl(min)}; za mało historii do porównania.` |
| double | `Możliwe podwójne obciążenie: {nazwa}, {kwota} ({dd.mm})` | warn | `Ta sama kwota z tego samego konta także {dd.mm other_day}.` |
| fee | `Nowa opłata bankowa: {kwota} ({dd.mm})` | info | nazwa |

`link = f"/transactions?account={account_id}&date_from={od}&date_to={t.day}&direction=out"`, gdzie
`od` = `other_day` dla `double`, inaczej `t.day` (daty ISO).

### Panel
- `GET /inbox` przekazuje do szablonu `alert_min=alerts.min_amount(panel.conn)`.
- `POST /inbox/alert-min`, `value: int = Form(..., ge=1, le=alerts.MAX_MIN)`: zapis,
  `panel.service.refresh_soon()`, `panel.redirect(request, "/inbox")`.
- `inbox.html`, przed końcowym akapitem `small muted`: sekcja `<section class="card">` z formularzem
  `class="actions-row small" method="post" action="{{ base }}/inbox/alert-min"`: etykieta
  „Alert dużego wydatku od (zł)” z `<input type="number" name="value" min="1" max="1000000" step="1" required>`
  i przycisk „Zapisz” (`class="secondary tap"`). Pod spodem `p.small.muted`: „Alert pojawia się, gdy
  wydatek przekracza ten próg i jest większy niż 95% wcześniejszych płatności u tego sprzedawcy
  (albo w tej kategorii).” Bez nowego CSS.

**Seamy testów (TDD, test najpierw):** `alerts.find` na `Snapshot` księgi w pamięci (fikstura `conn`
i `add` z `tests/test_categorize_engine.py`); `inbox.spend_alerts` (jak `cards()` w
`tests/test_inbox_invoices.py`); trasy `GET /inbox` i `POST /inbox/alert-min` (fikstury jak
w `tests/test_web_recurring.py`). Testy ustawiają `kv` `alerts_since` na datę sprzed transakcji.
Przypadki: pierwsze wywołanie zapisuje `since` i nie alarmuje o starszych; okno 14 dni (13 dni temu tak,
14 nie); próg minimalny (499 nie, 500 tak bez historii); baza sprzedawcy >= 5 (kwota równa p95 nie,
większa tak); sprzedawca < 5 → baza kategorii >= 10; historia starsza niż 365 dni się nie liczy;
członek aktywnej serii i rata (`kind="loan"`) bez alertu; podwójne: ten sam dzień i 1 dzień tak,
2 dni nie, inne konto nie, inna kwota nie, 19,99 nie, `cash` nie; opłata `fee` daje tylko kartę opłaty;
wpływ (kwota dodatnia) nic; klucze dwóch identycznych kart różnią się id; karta usunięta
(`inbox.delete`) nie wraca w `inbox.visible`; zapis progu zmienia wynik; `value=0` → 422 i próg bez zmian.
Dane testowe wyłącznie neutralne i zmyślone (repo PUBLIC), nazwy typu „Sklep Testowy”.

**Test:** w `budget/app` worktree: `BUDGET_OPTIONS_PATH=/nonexistent PYTHONPATH=src /config/addons/ha-budget-app/budget/app/.venv/bin/python -m pytest -q --basetemp=/dev/shm/m39e1 -p no:cacheprovider tests/test_alerts.py tests/test_web_recurring.py tests/test_web.py tests/test_inbox_invoices.py`,
plus `ruff check .`, `ruff format --check .`, `mypy` tym samym interpreterem (`python -m ...`). Po testach
`rm -rf /dev/shm/m39e1`.

**DONE:** opisane zachowanie pokryte testami; wymienione pliki testów, ruff i mypy zielone — z liczbą
testów z pytest.

**NIE RÓB:** migracji, pusha/powiadomień (to E2), zmian w `config.yaml`, `settings.py`, `service.py`,
`snapshot.py`, `ha_publisher.py`, wersji i CHANGELOG, commitów, nowych klas CSS.

## Weryfikacja po wylądowaniu (robi rodzic)
Pełny pytest (plikami przy braku miejsca na `/dev/shm`); `alerts.find` na kopii księgi dev z `since`
cofniętym o 12 miesięcy: liczba kart zgodna rzędem z `POMIAR_M39.md` (tylko liczby na wyjściu).

## Rollback
`wt drop` przed lądowaniem; po nim `git revert`. Bez migracji (`kv`).
