# M40 — Gwarancje i zwroty (wydanie 0.84.0)

Wywiad 2026-12-05. M41 (koszt domu) **odłożone** decyzją usera: harmonogram kredytu zaczyna się 14.09.2026,
wcześniejsze raty nie mają podziału na odsetki i kapitał.

## Ustalenia z wywiadu

| Temat | Decyzja |
|---|---|
| Gwarancje | propozycje z faktur połączonych z płatnością w kategorii Elektronika / Wyposażenie i remont, pozycja ≥ 200 zł (bez pozycji: cała faktura); potwierdza user |
| Długość | domyślnie 24 mies., edytowalna; karta w dzwonku 30 dni przed końcem, bez pusha; link do PDF |
| Zwroty | „zwracam” przy transakcji (kwota, termin domyślnie 14 dni) oraz automatycznie z faktury korygującej |
| Parowanie | wpływ od tego samego sprzedawcy, kwota ±1 zł, od dnia zakupu do terminu + 30 dni; jeden wpływ = jedno oczekiwanie |
| Alarm | po terminie karta w dzwonku + push (`alert_notify_service`) |
| Widok | zakładki „Gwarancje” i „Zwroty” na ekranie Faktury |
| Wydanie | jedno, 0.84.0, po wszystkich etapach |

## Etapy

| Etap | Treść | Status |
|---|---|---|
| E1 | Dane: migracja 036, `warranty.py`, `refunds.py`, wywołanie po synchronizacji | ✅ 7d60e38 (pytest 2067, ruff, mypy; verifier APPROVE + 3 poprawki) |
| E2 | Dzwonek (`warranty_proposals`, `warranty_ending`, `refund_overdue` + push) i UI (zakładki na `/faktury`, „zwracam” przy transakcji) | ✅ a707a92, e86859c, 570d0d2 + układ (pytest 2107, ruff, mypy; 2× verifier APPROVE; przeglądarka 390 px na kopii księgi, konsola czysta) |
| E3 | Korekty: Budżet czyta `rodzaj`/`koryguje` z `faktury.json` (kolumny `kind`/`corrects`, migracja 037); stack `faktury-sklepy` je zapisuje | ✅ 14a5329 (pytest 2150, ruff, mypy; verifier APPROVE; stack: 13 testów, wdrożony w E4) |
| E4 | simplify → code-review → release 0.84.0 → weryfikacja na żywo → stack `up -d --build` po pytaniu | ✅ v0.84.0 (pytest 2156, CI zielone; na żywo 0.84.0, 1 propozycja gwarancji, konsola czysta); stack wdrożony 2026-12-05 (healthy, `rodzaj` w 129 wpisach `faktury.json`) |

Przed każdym etapem `docs/PLAN_M40_E<n>.md` z sekcją **Wykonawca**.

## Uwagi po E1 (do E2)
- `Service.link_extras()` nie jest wołane po ręcznym wyborze faktury w panelu ani po zmianie kategorii —
  E2 ma je wywołać po tych akcjach (inaczej propozycja pojawi się dopiero po synchronizacji).
- Parowanie zwrotu: pierwsze nieogólne słowo sprzedawcy (≥3 znaki), kwota ±1,00, od dnia zakupu do terminu + 30 dni
  (liczone od dnia zakupu, nie od utworzenia oczekiwania).
- Znane ograniczenia: zmiana kolejności pozycji po reimporcie faktury może pomylić gwarancje; odrzucona
  gwarancja blokuje tę pozycję także po połączeniu faktury z inną płatnością.

## Uwagi po E2
- Pierwsze dwa punkty uwag po E1 załatwione: `link_extras()` po akcjach w panelu i imporcie CSV; `propose` usuwa
  nieaktualne propozycje.
- Przegląd w E4: karta błędu pusha jest wspólna dla alertów i zwrotów (decyduje ostatni wynik w przebiegu);
  brak testu sekcji „Dopasowane” na `/faktury/zwroty`.

## Uwagi po E3
- Stack wdrażamy dopiero po wydaniu 0.84.0 (0.83.0 nie zna `rodzaj` i mógłby połączyć korektę z wydatkiem).
  Zmienione `reader.py`, `feed.py`, `test_stack.py`; kopie `*.bak-20261205-m40`.
- Przegląd w E4: korekta w obcej walucie nie dopasuje wpływu w PLN; numery korekt zostają w `numbers`
  w `invoice_link.match`; ręczne oczekiwanie, które przejęło korektę, nie ma dopisku „z korekty”;
  korekty odrzucone wcześniej jako `nie-faktura` nie są czytane ponownie.

## Uwagi po E4 (nienaprawione, świadomie)
- Ręczne otwarte oczekiwanie przejmuje korektę o dowolnej kwocie i zachowuje swoją (tak mówi plan E3).
- Gwarancja jest wiązana z pozycją po numerze: reimport zmieniający kolejność może pomylić gwarancje już rozstrzygnięte.
- Karta błędu pusha jest wspólna dla alertów i zwrotów (decyduje ostatni wynik w przebiegu).
- Trwały błąd `link_extras` widać tylko w logu.
- Usunięcie transakcji CSV bez następcy kasuje jej gwarancje i oczekiwania (jest ostrzeżenie w logu).

## Weryfikacja
`uv run pytest --basetemp=/dev/shm/...` w `budget/app` (plikami przy braku miejsca), ruff, mypy; dla stacku
`python -m pytest test_stack.py`; przeglądarka na kopii księgi przed wydaniem.

## Rollback
Add-on: instalacja 0.83.0 / backup z aktualizacji; migracje 036/037 tylko dodają. Stack: przywrócenie
`reader.py` i `feed.py` z kopii i `up -d --build`; Budżet ignoruje korekty bez pól. Push wyłącza pusta `alert_notify_service`.
