# M42-release-fix — poprawki po recenzjach (kontrakt wykonawcy)

Wykonawca: `sonnet-worker` (ryzyko: pieniądze, migracja), jedna paczka. Testy najpierw. Ścieżki od
`budget/app/src/budget/`. Repo jest publiczne: w testach i tekstach tylko dane syntetyczne, bez nazw banków.

## A. Punkt startu i ręczna korekta kapitału (`loan_compare.py`, `loan.py`, migracja 041)
Migracja 041 nie była wydana — wolno ją rozszerzyć.
- Nowe kolumny `loan`: `compare_principal TEXT`, `compare_principal_date TEXT`, `compare_first_payment_date TEXT`
  (NULL). `loan.save` ustawia je w chwili włączenia albo zmiany `compare_loan_id`: z pierwszego śladu
  `loan.reprices`, a bez śladu z zapisywanych wartości. Ten sam `compare_loan_id` przy kolejnym zapisie → bez
  zmian. Wyłączenie porównania → NULL.
- `compare` i `fixing_days` biorą start z tych kolumn.
- Spójność łańcucha: zbiór dozwolonych stanów (kapitał, data) zaczyna się od punktu startu; każdy ślad musi mieć
  `(old_principal, old_principal_date)` w zbiorze i dodaje `(principal, reset)`; na końcu
  `(lo.principal, lo.principal_date)` musi być w zbiorze (ręczne cofnięcie przeliczenia jest więc dozwolone).
  Porównanie kwot jako `Decimal`. Niespójność → `Comparison(problem=...)`: „Kapitał kredytu zmieniono ręcznie
  (np. po nadpłacie), więc porównanie zawyżałoby albo gubiło różnicę.” Żadnej kwoty.
- Karta pokazuje, od czego liczy: „Od kapitału X zł na dzień dd.mm.rrrr” (korekty sprzed włączenia porównania
  bez śladu nie da się wykryć, więc punkt startu ma być widoczny).

## B. Sumowanie i ostrzeżenia (`loan_compare.py`, `_loan_compare.html`)
- Wiersze po unii dni bazy i faktycznych; po spłacie jednej strony jej odsetki = 0. `missing` tylko dla dni bazy
  ≤ dziś bez raty faktycznej, które są przed ostatnią ratą faktyczną (dziury); takie dni dalej nie wchodzą do sum.
- Gdy użyto zastępczej `old.rate` (zmiana w dniu startu bez notowania) → flaga i zdanie na karcie.
- Gdy po `principal_date` są raty ≤ dziś po dniu zmiany stopy, którego przeliczenie jeszcze nie weszło
  (zob. `loan_sim.due_resets`/`pending`) → „Kwota do dziś jest wstępna: czeka przeliczenie oprocentowania.”
- Pod kaflami data i nazwa ostatniego notowania użytego w prognozie.

## C. Notowania (`service.py`, `inbox.py`, `web/routes_loan.py`)
- `watch_wibor`: dni porównania na KOŃCU `wanted` (`wibor.refresh` przerywa na pierwszym błędzie).
- `inbox.wibor_error`: także wskaźniki kredytów porównawczych; tekst szczegółu prawdziwy dla obu przypadków.
- Po udanym zapisie kredytu z `compare_loan_id` uruchom w tle `service.watch_wibor` (użyj istniejącego w repo
  wzorca zadań w tle; zapis nie czeka na sieć, błąd trafia do logu).

## D. Walidacja (`loan.save`)
- `compare_loan_id` typu „²” albo 20 cyfr → `LoanError`, nie 500. Kredyt porównawczy musi być zarchiwizowany.

## E. Wygląd (`_loan_compare.html`, `_loan_calc.html`, `_loan_macros.html`, `web/charts.py`, `app.css`)
- Kafle: etykiety „Do dziś” i „Do końca”; dopisek pod „Do końca”: „szacunek przy dzisiejszych stopach”.
  Przed pierwszą ratą (i `missing == 0`): wartość „0,00 zł”, dopisek „pierwsza rata dd.mm.rrrr”.
- `compare_chart`: opisy osi Y nieucięte (`RATE_LEFT` zamiast `LEFT`), `top = nice_ceiling(high)`;
  przy jednym wierszu jedna etykieta X.
- Odmiana: „Brakuje …” → `plural("raty","rat","rat")`; „(N rat …)” → `plural("rata","raty","rat")`.
- Pary „nadpłata X” / „saldo Y” / „rata ±Z” w harmonogramie kalkulatora nie łamią się w środku (nowrap).

## Testy do dopisania (poza testami dla A–D)
- `service.watch_wibor`: aktywny POLSTR + archiwalny WIBOR → dzień fixingu z porównania w `wanted` dla `WIBOR3M`.
- Zastępcza `old.rate` różna od stawki nowego kredytu (dziś wszędzie 6%, test niczego nie rozróżnia).
- Kafle: „więcej o”, „tyle samo” (dokładne kwoty z bloku `stats`); stan `missing > 0` w HTML.
- Kalkulator: „rata +” przy `wibor_delta=1`, „rata −” przy `variant=lower`.

## DONE
W `budget/app`: `uv run --extra dev pytest -q --basetemp=/dev/shm/m42f`, `uv run --extra dev ruff check .`,
`ruff format --check .`, `mypy src` — wszystko zielone.

## NIE RÓB
Zmian w `loan.run`/`schedule`/`history`, parserach w `wibor.py`, sensorze, czacie, wersji i CHANGELOG;
bez `rm -rf`, commitów i pushy; bez `loan.history(until)`, bisectu w `_OldRate`, `set_compare`, makra SVG.

Rollback: `git revert`; kolumny NULL-owe są nieszkodliwe dla 0.85.0.
