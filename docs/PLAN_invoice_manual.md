# 0.81.0 — ręczne przypisanie faktur, których nie dało się wybrać

## Problem
Chipy „Pasująca faktura” pokazywały tylko faktury prawie spełniające warunki automatu (numer albo kwota
w oknie dat, wyłącznie złote). Nie dało się wybrać faktury w obcej walucie, z inną kwotą ani opłaconej po terminie.

## Rozwiązanie (`invoice_link.py`)
- Wybór ręczny obejmuje faktury z poczty w każdej znanej walucie; automat zostaje przy złotych.
- Druga grupa chipów: faktury dostawcy płatności wystawione do 45 dni od niej, przy dowolnej kwocie;
  najpierw zgodne kwotą, potem od najbliższej, najwyżej 8.
- Alias marki dla sprzedawcy o nazwie krótszej niż `MIN_PATTERN`, z własnym wyrażeniem (`STRICT`).

## Znane ograniczenie
Płatność podzielona na kategorie nie pokazuje chipów faktur (zachowanie sprzed zmiany).

## Rollback
Revert commitu i poprzednia wersja add-onu; powiązania odłącza „to nie ta faktura”.
