# M41: kredyt na POLSTR 1M i grupowana nawigacja (0.85.0)

## Zakres

- Konwencja kredytu do wyboru: WIBOR 3M / POLSTR 1M, liczenie dni 30E/360 lub rzeczywiste/365, rata do grosza
  lub w górę do złotówki (migracja 038).
- Notowania POLSTR 1M z GPW Benchmark, prognoza i dzwonek per wskaźnik, wykres historii obu stóp.
- Automatyczne przeliczenie kredytu POLSTR 1M w dniu zmiany stopy (migracja 040), push w dniu raty i przy dużej
  zmianie wskaźnika (opcja `loan_rate_alert_pp`).
- Serie cykliczne: miesiąc startu (migracja 039), kwota miesiąca z harmonogramu kredytu.
- „Promocje w toku”: wpływ miesięczny, nagroda z terminem, kroki z terminem.
- Nawigacja u góry w grupach.

## Status

Wydane 2026-12-08 jako 0.85.0 (`8e3d0e9`): 2362 testy, ruff, mypy, CI zielone; add-on zaktualizowany. Zweryfikowane na żywo 2026-12-08 (panel przez Ingress, 360/390 px, encja kredytu).

## Znane ograniczenia

- Po ręcznym przesunięciu daty kapitału o kilka rat te raty nie mają kwot z harmonogramu.
- Ostatni miesiąc promocji kończący się przed 25. nie dostaje przypomnienia o wpływie.
- Warunek „nagroda” dopasowuje samą kwotę wpływu.
- Stawki prognozy i promocji pokazywane z kropką zamiast przecinka.
- Po dodaniu kredytu z nowym wskaźnikiem prognoza pojawia się dopiero po porannym obiegu notowań.

## Rollback

Poprzednia wersja add-onu; migracje addytywne.
