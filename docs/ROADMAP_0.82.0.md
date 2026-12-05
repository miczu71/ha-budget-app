# 0.82.0 — automat łączy więcej faktur

## Cel
Faktury, które dotąd trzeba było wybierać ręcznie (albo się nie dało), łączy automat. Zawsze tylko para
jednoznaczna po obu stronach; kategorii nie ruszamy; „to nie ta faktura” odłącza.

## Etap 1 (jeden, dwie rozłączne paczki w dwóch repo) — status: ZROBIONY 2026-12-05 (Budżet 958624d, pv_roi 36970fc; lokalnie, bez pusha)

### W1 Budżet (ryzyko: pieniądze) — Wykonawca
Pliki: `budget/app/src/budget/invoice_link.py`, `fx.py`, `service.py`, `budget/app/tests/test_invoice_link.py`
(+ test fx), `CHANGELOG.md`. Bez bumpa wersji.
1. Stała opłata sprzedawcy z poczty: operator „P4” (wzorzec PLAY) dolicza 1,99 zł; działa jak `Vendor.fee`.
2. Alias `AUTOBAHNEN` → `ASFINAG`.
3. Waluta obca: kwota w zł pasuje, gdy mieści się w `kwota × kurs NBP × [0,99; 1,04]` (`fx.Rates.get` na dzień
   płatności; brak kursu = nie pasuje). Automat (poczta, bez „do sprawdzenia”): sprzedawca wskazany i płatność
   od wystawienia −3 do +3 dni.
4. Numer faktury z poczty (≥ 7 znaków, z cyframi) w tytule dowolnego wolnego wydatku, także bez nazwy
   sprzedawcy: łączy tylko, gdy zgadza się też kwota (zł co do grosza / z opłatą, obca w widełkach kursu);
   bez warunku daty (data z faktury bywa źle odczytana); obejmuje „do sprawdzenia” i walutę obcą. Także w `choices`.
5. Pośrednik płatności (`ALLEGRO`, `PAYPRO`, `PAYU`, `PRZELEWY24`): trzeci przebieg automatu, tylko faktury
   z poczty w PLN bez „do sprawdzenia” i bez kandydatów z przebiegów 1–2; kwota co do grosza w zwykłym oknie
   poczty; płatność nie wymienia numeru innej faktury; jednoznacznie po obu stronach.
6. `choices`: grupa „sama kwota w oknie” obejmuje też walutę obcą (widełki kursu, ±3 dni).
7. Kursy dla walut faktur (nie tylko kont): dociągnięte przed dopasowaniem, od najstarszej daty faktury
   obcej − 200 dni; błąd sieci nie blokuje dopasowania ani importu.

Seamy testów: `invoice_link.match`, `invoice_link.choices`, funkcja dociągająca kursy z wstrzykniętym `get`.
Test: w `budget/app`: `BUDGET_OPTIONS_PATH=/nonexistent .venv/bin/python -m pytest -q`, `ruff check .`,
`ruff format --check .`, `mypy`.
DONE: nowe testy dla każdego punktu (w tym przypadki negatywne: dwie płatności, kwota poza widełkami,
brak kursu), całość zielona.
NIE RÓB: migracji bazy, zmian szablonów/UI, bumpa wersji, commitów, prawdziwych kwot i nazwisk w testach.

### W2 pv_roi (ryzyko: pieniądze) — Wykonawca
Repo `~/dev/pv_roi_tracker`. Pliki: `invoice_feed.py` (ew. `invoice_parser.py`), test, `CHANGELOG.md`.
Gdy `_transfer_amount` nie uzgodni brutto z rekordami (żadna grupa due+used ≠ brutto), a w lokalnym PDF jest
kwota z blankietu przelewu `Do zapłaty PLN ***123,45***` z `0 < kwota < brutto`, eksport podaje ją jako `kwota`
(`brutto` zostaje). Uzgodnione przypadki zostają bez zmian. PDF czytany pypdf; błąd odczytu = jak dziś.
Seam: `invoice_feed.export`. DONE: testy (nadpisanie, uzgodnione bez zmian, brak blankietu, uszkodzony PDF),
całe `pytest -q` zielone. NIE RÓB: bumpa wersji, commitów, zmian w księgowaniu faktur, realnych danych w testach.

## Weryfikacja przed wydaniem (rodzic)
- `match` na kopii żywej bazy bez ręcznych powiązań z 2026-12-05: odtwarza ≥ 25 z 30, zero par innych niż
  potwierdzone ręcznie.
- Regex W2 przez pypdf na prawdziwych PDF-ach: zmienia kwotę tylko tam, gdzie zgadza się z płatnością.

## Wydanie
Budżet 0.82.0 i pv_roi (patch/minor) po verifierach; skill `release`. Rollback: poprzednie wersje add-onów;
błędne pary odłącza „to nie ta faktura”.

## Poza zakresem
Kilka faktur na jedną płatność. Łączenie Taurona „przy dowolnej kwocie” w Budżecie odrzucone (dałoby błędną parę).

## Wynik etapu 1
- Verifier: W1 APPROVE (+ moja poprawka: faktura „do sprawdzenia” konkuruje w przebiegu pośrednika; 1893 testy,
  ruff i mypy czyste), W2 APPROVE (1712 passed, 23 skipped).
- Kopia bazy sprzed ręcznych powiązań: automat 25 nowych par, 0 błędnych (19 z 30 ręcznych + 6 z 7 dodatkowych).
  Cel „≥ 25 z 30” nieosiągnięty: reszta wymaga ręcznego wyboru (po terminie, inna kwota/nazwa, „do sprawdzenia”,
  dwie faktury na tę samą kwotę); jedną dołoży pv_roi.
- pv_roi na kopii prawdziwych danych: zmieniają się 2 kwoty z 82, obie zgodne z płatnością.

## Wydanie — ZAMKNIĘTE 2026-12-05
- Po simplify i przeglądach (bez uwag blokujących): opłata tylko dla P4 po słowie w nazwie, pośrednik jako całe słowo,
  odrzucona faktura nie blokuje przebiegu pośrednika, kursy faktur najwyżej 5 lat wstecz i logi, w pv_roi więcej niż
  jeden blankiet zostawia brutto. Kopia bazy: nadal 25 par, 0 błędnych. Testy: Budżet 1899, pv_roi 1713.
- Budżet 0.82.0 i pv_roi 0.64.1 wydane i zainstalowane. Na żywo: start Budżetu dodał 33 pary automatyczne
  (31 na świeżo zaimportowanych fakturach), sprawdzone kwoty, kursy i opłaty. Panel przez Ingress: wersja, karty
  z fakturą w EUR, telefon 390 px, konsola bez błędów.
- pv_roi: 2 kwoty z blankietu. Symulacja importu na kopii bazy: obie zgodne z płatnością (różnica = stała opłata),
  obie już połączone. Budżet wczyta je przy synchronizacji 06:30.
