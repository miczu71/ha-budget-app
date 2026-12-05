# M39 — Dzwonek po synchronizacji (alerty, odnowienia, opłaty bankowe)

Wywiad 2026-12-05. Kolejne milestone'y z tej samej rundy propozycji (osobny wywiad przed każdym):
**M40** gwarancje i zwroty (na fakturach M38), **M41** roczny koszt domu (media M37, prąd, kredyt M9,
ubezpieczenie; rocznie i na m²).

## Ustalenia z wywiadu

| Temat | Decyzja |
|---|---|
| Alerty | nietypowo duży wydatek, podwójne obciążenie, nowa opłata bankowa |
| Próg „dużego” | z historii sprzedawcy/kategorii, nie niżej niż kwota minimalna ustawiana w panelu |
| Kanał | wszystko w dzwonku; push tylko przy dużym wydatku i podwójnym obciążeniu |
| Odbiorca pusha | nowa opcja add-onu `alert_notify_service` (jedna osoba), osobna od `notify_service` |
| Odnowienia | każda aktywna roczna seria wydatkowa, karta 30 dni przed terminem, kwota ostatnia + r/r |
| Opłaty | sekcja w Wydatkach: ten rok vs poprzedni + lista; bez kafelka |
| Wydanie | jedno, po wszystkich etapach |

## Domyślne rozstrzygnięcia (do weta)

- Alerty liczą się tylko dla transakcji z datą od włączenia M39 (bez zalewu z historii).
- Karta alertu żyje 14 dni; usunięcie z dzwonka jest trwałe (istniejące `inbox.delete`).
- Push jest jednorazowy na transakcję (bez ponawiania co 24 h jak w `Notifier`); lista wysłanych w `kv`.
- Progi z E0 (`POMIAR_M39.md`): duży = powyżej p95 z historii i ≥ 500 zł (domyślne minimum); podwójne =
  ten sam sprzedawca, konto i kwota w oknie 1 dnia, od 20 zł, bez gotówki. Pomijane: serie, skarbonki,
  oszczędności, przelewy własne, raty, spłaty karty. Przewalutowanie nie jest osobną transakcją.
- Nowy sprzedawca z zagranicy: poza zakresem.
- Bez migracji bazy (stan w `kv`); kwota minimalna: pole w panelu.

## Etapy

### E0 — pomiar progów (bez kodu produkcyjnego) ✅ 2026-12-05
Skrypt w scratchpadzie na kopii danych dev (tylko liczby na wyjściu, nic do repo poza podsumowaniem):
ile kart na miesiąc dałby każdy wariant progu (p95 / mediana×k, kwoty minimalne) i okna podwójnego
obciążenia (0 / 1 / 2 dni); czy przewalutowanie występuje jako osobna transakcja `Kind.FEE`.
Skill `pomiar`. DONE: tabela wariantów w `docs/POMIAR_M39.md` (bez kwot i nazw), wybrany wariant
≤ ~4 karty „dużego”/podwójnego na miesiąc.

### E1 — wykrywanie i karty w dzwonku ✅ 2026-12-05
Nowy moduł `budget/alerts.py` (czyste funkcje na `Snapshot`): duży wydatek, podwójne obciążenie,
nowa opłata; dostawcy w `inbox.PROVIDERS` (tytuł karty zawiera datę i sprzedawcę → osobny klucz);
pole kwoty minimalnej w panelu (`kv`). Testy: `tests/test_alerts.py`. TDD.
Zrobione (`PLAN_M39_E1.md`): 1922 testy plikami (jeden błąd naprawiony: `alerts_since` zapisywane w
`Service.__init__`), ruff, mypy; na kopii księgi 12 mies.: duże 27, podwójne 4, opłaty 4 — zgodnie z E0.
Dla E2: źródło alertów to `alerts.find(snapshot, today)`.

### E2 — push ✅ 2026-12-05
`config.yaml`, `settings.py`, `run.sh`/`translations`: `alert_notify_service` (walidacja `_NOTIFY_RE`);
wysyłka w `service.refresh` po `notifier.process`, przez `ha.notify`, błąd nie zatrzymuje synchronizacji.
Testy: jednorazowość, brak opcji = brak pusha, błąd HA = ponowienie przy następnym odświeżeniu.
Zrobione (`PLAN_M39_E2.md`, 1799744): `Service.push_alerts` (lista w `kv` `alerts_pushed`, blokada na
równoległe odświeżenia), tekst wspólny z kartą (`inbox.alert_item`); 1935 testów plikami, ruff, mypy.
Do sprawdzenia w E5 na żywo: czy push dochodzi i czy dotknięcie otwiera transakcje.

### E3 — przed odnowieniem ✅ 2026-12-05
Dostawca w `inbox`: aktywne serie `cadence == "Y"`, wydatkowe; termin z `recurring.schedule.due_date`;
karta od 30 dni przed terminem, link `/recurring`, bez pusha. r/r tylko przy ≥2 płatnościach.
Zrobione (`PLAN_M39_E3.md`): `inbox.renewals`; ręczny termin liczony także po minięciu terminu z
historii (poprawka po REJECT verifiera); r/r względem płatności sprzed ≥270 dni. 1956 testów plikami,
ruff, mypy; na kopii księgi: 3 aktywne roczne serie wydatkowe, dziś 0 kart, 3 w ciągu 12 mies.

### E4 — opłaty w Wydatkach ✅ 2026-12-05
Sekcja w `templates/spending.html` + `routes_spending.py`: suma `Kind.FEE` w roku vs ten sam okres
poprzedniego roku, lista pozycji (zwijana). UI: skill `impeccable`, zrzuty 390 px i desktop.
Zrobione (`PLAN_M39_E4.md`): `spending.fees`, karta „Opłaty bankowe” na dole Wydatków (rok oglądanego
miesiąca do dziś). Po zrzutach: opłaty 0,00 zł pomijane, bez różnicy r/r przy niepełnej historii
poprzedniego roku, `tabular-nums` na liście. 1971 testów plikami, ruff, mypy; zrzuty 390/1280 bez błędów
konsoli i przewijania w poziomie.

### E5 — wydanie ✅ 2026-12-05 (Budżet 0.83.0)
`simplify` → `code-review` (+ silent-failure-hunter, pr-test-analyzer, security) → `release` →
ustawienie `alert_notify_service` w opcjach add-onu → weryfikacja na żywo przez Ingress.

Zrobione: simplify (7737bdd), przeglądy i poprawki (a4848d4: błąd pusha jako karta w dzwonku, bez
ponawiania po przekroczeniu czasu, bez serii po obniżeniu progu, karty ukryte nie idą na telefon, opłaty
w innej walucie liczone osobno, r/r tylko wobec płatności sprzed 270–460 dni), 1985 testów plikami,
wydanie v0.83.0, aktualizacja z kopią add-onu, `alert_notify_service` ustawione, restart. Na żywo przez
Ingress: wersja 0.83.0, pole progu 500, karta „Opłaty bankowe” (3 pozycje, porównanie r/r), konsola czysta,
390 px bez przewijania w poziomie. Wysłany testowy push z linkiem do Transakcji.

Otwarte:
- opłaty z konta osobistego: z API bank nie daje typu opłaty, rozpoznaje je dopiero import CSV (brak
  przykładu z API; po pierwszej takiej opłacie dopisać regułę w `kinds.from_api`);
- pierwszy prawdziwy alert na żywo (karta i push) — jeszcze nie wystąpił;
- karta „Przed odnowieniem” pomija ręczne „pomiń ten okres” i dopasowanie terminów z widoku miesiąca.

Przed E1 i dalej: `docs/PLAN_M39_E<n>.md` z sekcją **Wykonawca**.

## Weryfikacja
`uv run pytest` w `budget/app` (`--basetemp=/dev/shm/...`, plikami przy braku miejsca), ruff, mypy.

## Rollback
Brak migracji: instalacja poprzedniej wersji / backup add-onu robiony przy aktualizacji. Wyłączenie
pusha: pusta `alert_notify_service`.
