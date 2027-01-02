# Budżet 0.89.3: poprawki po kontroli obliczeń (02.01.2027)

## Kontekst

Kontrola logów i ekranów na żywo (0.89.2) pierwszego dnia po zmianie roku. Obliczenia puli miesiąca,
bilansu, prognozy do wypłaty i majątku się zgadzają. Do poprawy:

1. `/year` dolicza fałszywy wpływ: zwrot netto sprzed roku jest powtarzany jako coroczny („roczne bez
   serii” wychodzi ujemne).
2. Tydzień pokazuje ujemne „wydane” i ujemny limit (skutek zwrotów).
3. „Pokrycie 0%” w Wydatkach, gdy w miesiącu nie ma żadnego wydatku.
4. „Rok w liczbach”: rata kredytu występuje pod trzema nazwami sprzedawców.
5. „Stopa oszczędności” to udział przelewów na oszczędności, nazwa myli przy ujemnym bilansie.

Decyzja: zwroty powiększające pulę w miesiącu wpływu są poprawne, `flex.py` bez zmian.

## Zmiany (ścieżki względem `budget/app/src/budget/`)

1. `year.py` `_seasonal_spent`: każda podkategoria jako `max(wydatek netto, 0)`. Backtest korzysta z tej
   samej funkcji.
2. `_payday_hero.html`, `_forecast.html`: przy `w.spent < 0` „zwroty przewyższają wydatki o X · zostało Y”.
3. `spending.html`: przy `m.coverage.txns == 0` „—”.
4. `spending.py` `_merchant_group`: opisy rat kredytu grupowane jako „Rata kredytu” (tylko wyświetlanie).
5. `recap.html`, `summary.py`, `ask/sources.py`: „Odłożone z wpływów”.

## Weryfikacja i rollback

Testy na danych syntetycznych, ruff, mypy, `simplify`, `code-review`, CI, wydanie 0.89.3 z kopią add-onu.
Na żywo: `/year`, `/`, `/spending`, `/recap`, logi. Rollback: kopia add-onu z aktualizacji i `git revert`.
