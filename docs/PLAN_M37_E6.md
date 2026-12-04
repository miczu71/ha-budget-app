# M37 E6 — faktury w dzwonku

Kontrakt źródła: `ROADMAP_M37.md`. Jedno wydanie Budżetu po tym etapie.

## Reguły

1. Źródło kart: `invoice_link.unpaid` (to samo co prognoza): niepołączona, `nieoplacona`/`czesciowo`,
   `due_amount > 0`. `w_toku` i opłacone nie dają kart, więc pierwszy import (historia opłacona) nie
   zgłasza nic i `first_seen` nie jest potrzebne.
2. Jedna karta na fakturę. Termin przed dziś: „Faktura po terminie” (`warn`). Inaczej, także bez
   terminu: „Nowa faktura” (`info`; `warn`, gdy termin za ≤ 3 dni). Karta znika po opłaceniu.
3. `kind` zawiera id faktury (klucz ukrycia nie zderza się przy stałych kwotach); przejście po
   terminie to nowa karta. Tytuł: dostawca, kwota do zapłaty, pełna data terminu; bez numeru.
4. Link `/faktury`.

## Wykonawca

Bez workera (poniżej 5 edycji): `inbox.py` i `tests/test_inbox_invoices.py` robię sam (tdd), potem verifier.

## Rollback

`git revert` commitu etapu; bez migracji.
