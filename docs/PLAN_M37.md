# M37 — Magazyn faktur za media (MPWiK, Tauron, kolejne)

Status: zaplanowane 2026-12-04, wywiad (`grill-me`) i plan etapów przed startem.

## Cel

Budżet zbiera faktury za media w ogólnym magazynie — wszystkie, które nie przychodzą z add-onu Zakupy
(paragony Lidla mają własną ścieżkę `lidl_link.py`). Wymagania:

1. faktura widoczna przy transakcji płatności,
2. nieopłacona faktura w prognozie „Do wypłaty”,
3. karta w dzwonku (nowa faktura, po terminie).

## Źródła na start

- **MPWiK:** zewnętrzny skrypt publikuje encję `sensor.mpwik_ostatnia_faktura`; atrybut `faktury` ma
  12 ostatnich (numer, data_wystawienia, kwota, termin_platnosci, status, do_zaplaty, w_toku).
  Płatności są w księdze jako transakcje kartą, bez numeru faktury w opisie.
- **Tauron:** faktury importuje add-on `pv_roi_tracker` (eBOK, JSON API od 0.50.0). Sposób
  udostępnienia ich Budżetowi do ustalenia w E0.

## Etapy

- **E0 — kontrakt źródła (sonda, bez kodu Budżetu).** Jeden format: lista `{zrodlo, numer,
  data_wystawienia, kwota, termin_platnosci, do_zaplaty, status, okres?}`. MPWiK już go spełnia.
  Dla Tauronu sprawdzić dane i API `pv_roi_tracker`; rekomendacja: taka sama encja z atrybutem
  `faktury` (Budżet czyta oba źródła przez `ha_client.get_state`), alternatywa: plik w `/share` jak
  przy Lidlu. Wymaga małego wydania pv_roi.
- **E1 — magazyn.** Nowa migracja: tabela `invoice` (klucz źródło + numer, daty, kwota, do_zaplaty,
  status, seen_at); moduł `invoices.py` z rejestrem źródeł, odświeżany obok `lidl_link.load`
  (`service.py`). Historia zostaje w Budżecie, bo encja znika po restarcie HA i pokazuje tylko
  12 ostatnich. Brak źródła = cicha pomijka, nic nie znika z tabeli.
- **E2 — faktura przy transakcji.** Dopasowanie jak `lidl_link.match`: kwota co do grosza, data w oknie
  [wystawienie, termin + 3 dni], warunek tekstowy dostawcy, dokładnie jeden kandydat; tabele
  `txn_invoice` i `txn_invoice_reject` wzorem `019_lidl.sql`. Widok przy transakcji i ekran „Faktury”
  (lista, filtr źródła, status).
- **E3 — prognoza.** W `forecast.project` nieopłacona i niedopasowana faktura to pozycja
  `do_zaplaty` na `termin_platnosci`; zastępuje w tym okresie szacunek serii tego dostawcy
  (bez podwójnego liczenia).
- **E4 — dzwonek.** Dostawca w `inbox.PROVIDERS`: „Nowa faktura” i „Faktura po terminie” (bez
  płatności w toku). W wywiadzie: czy wyłączyć wtedy powiadomienia push skryptu MPWiK.

## Ryzyka i otwarte pytania

- Faktura zapłacona z konta spoza księgi nie znajdzie dopasowania; gdy źródło podaje `do_zaplaty = 0`,
  traktować ją jako opłaconą poza księgą.
- Tauron: prognoza, ujemne faktury rozliczeniowe i korekty.
- Repo publiczne: prawdziwe numery faktur i płatnika nie trafiają do testów ani fixtures.

## Weryfikacja

- `pytest`, ruff, mypy; testy dopasowania, prognozy i dzwonka na neutralnych danych.
- Dev: kopia księgi + podstawione źródła, dopasowanie do historycznych płatności obu dostawców.
- Po wydaniu przez Ingress: ostatnia płatność MPWiK ma fakturę, ekran „Faktury” pokazuje oba źródła,
  dzwonek zgodny ze statusami.
