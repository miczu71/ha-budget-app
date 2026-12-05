# Pomiar M39 E0 — progi alertów

## Kontrakt (zapisany przed pierwszym przebiegiem, 2026-12-05)
- Pytanie: który próg „dużego wydatku” i które okno „podwójnego obciążenia” dają łącznie ≤ 4,0 karty
  miesięcznie (średnia z 12 pełnych miesięcy 2025-12…2026-11), w tym podwójnych ≤ 1,0?
- Dane i komenda: kopia księgi dev (po migracjach), jeden skrypt `m39_pomiar.py` (poza repo); wyjście to
  wyłącznie liczby.
- Populacja: zaksięgowane wydatki liczone w budżecie, bez przelewów własnych, rat, spłat karty, opłat,
  członków aktywnych serii, skarbonek i oszczędności.
- Warianty „duży”: baza = wcześniejsze wydatki z 365 dni u sprzedawcy (≥ 5), inaczej w podkategorii (≥ 10),
  inaczej sam próg kwotowy. Metoda: `p95` | `med3` (3× mediana) | `max12` (1,2× dotychczasowe maksimum);
  minimum: 200 | 500 | 1000 zł.
- Warianty „podwójne”: ten sam sprzedawca, konto i kwota; okno 0 | 1 | 2 dni; minimum 0 | 20 | 50 zł.
- Dodatkowo (opis, bez kryterium): liczba opłat `Kind.FEE` miesięcznie; czy przewalutowanie jest osobną opłatą.

## Wyniki (12 miesięcy, 1328 wydatków w populacji; baza: sprzedawca 775, podkategoria 477, brak 76)

Karty „dużego wydatku” na miesiąc (maks. w miesiącu):

| metoda \ minimum | 200 zł | 500 zł | 1000 zł |
|---|---|---|---|
| p95 | 5,33 (10) | **2,25 (6)** | 1,17 (4) |
| med3 | 8,33 (12) | 3,00 (9) | 1,08 (4) |
| max12 | 3,75 (7) | 1,67 (5) | 1,00 (4) |

Podwójne obciążenie, runda 1 (z gotówką): przy minimum ≥ 20 zł 8 z 10–13 trafień to wypłaty z bankomatu.
Runda 2 (dołożona po rundzie 1, jedyna zmiana: bez `Kind.CASH`), na miesiąc:

| okno \ minimum | 0 zł | 20 zł | 50 zł |
|---|---|---|---|
| 0 dni | 1,58 | 0,17 | 0,00 |
| 1 dzień | 1,83 | **0,33** | 0,00 |
| 2 dni | 2,00 | 0,42 | 0,00 |

Opłaty: 0,33/mies. (w 4 z 12 miesięcy); przewalutowanie nie występuje jako osobna transakcja.

## Werdykt: GO
- Duży wydatek: `p95` z historii 365 dni (sprzedawca ≥ 5, inaczej podkategoria ≥ 10, inaczej sam próg),
  minimum domyślne **500 zł** (ustawiane w panelu).
- Podwójne obciążenie: ten sam sprzedawca, konto i kwota, okno **1 dzień**, od **20 zł**, bez gotówki.
- Razem ok. 2,6 karty/mies. (kryterium ≤ 4,0; podwójne ≤ 1,0).
- Ograniczenie: pomiar mierzy liczbę kart, nie trafność (brak etykiet). 50 zł dla podwójnych dało 0 trafień
  w roku, dlatego 20 zł.
- Opłaty: tylko `Kind.FEE`; osobnego alertu o przewalutowaniu nie ma z czego zbudować.
