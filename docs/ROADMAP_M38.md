# M38 — faktury ze sklepów z Gmaila do magazynu faktur Budżetu

## Context
Magazyn faktur (M37, Budżet 0.79.0) zbiera tylko media: Tauron (pv_roi) i MPWiK (stack). Każde źródło pisze
`/share/faktury/<źródło>/faktury.json` + PDF-y, a Budżet importuje je przy sync (`invoices.py`) i łączy
z płatnościami (`invoice_link.py`, stała lista `VENDORS`). User dostaje na Gmaila wiele faktur ze sklepów
i chce je mieć w Budżecie.

Decyzje usera (2026-12-04):
- **Bez IMAP i bez Gmail API/OAuth.** Droga: **Google Apps Script** w koncie usera zapisuje PDF-y do folderu
  na Dysku; TrueNAS pobiera tylko ten folder.
- Wybór maili: **automatyczne wyszukiwanie** (PDF + „faktura/invoice”), bez ręcznej etykiety.
- Odczyt pól: **parser (pdftotext + reguły znanych sklepów), LLM freellmapi jako zapas** — user akceptuje,
  że treść części faktur idzie do darmowych dostawców.
- Cel: **połączenie z transakcją** i **archiwum/gwarancje**. Bez prognozy i bez kart „nieopłacona” w dzwonku.

## Architektura
```
Gmail ──Apps Script (co 1 h, w koncie usera)──▶ Dysk: folder „Budżet – faktury” (+ index.json)
                                   │ Web App doGet?token=… (tylko lista i pliki z tego folderu)
TrueNAS stack `faktury-sklepy` (co 1 h) ──HTTPS──┘
   pdftotext → reguły sklepu → (brak) freellmapi auto:text, schemat JSON → faktury.json + PDF
   ──SSH (forced command, nowy klucz tylko do /share/faktury/sklepy)──▶ host HA
Budżet: import (bez zmian w mechanice) + dopasowanie wielu sprzedawców + archiwum z wyszukiwaniem
```
Na TrueNAS nie ma żadnego poświadczenia Google, tylko losowy token Web Appu (`~/.secrets/faktury-sklepy.env`).
Token daje dostęp wyłącznie do plików, które skrypt sam zapisał w folderze. Unieważnienie: nowy token albo
wyłączenie wdrożenia Web Appu.

## Etapy (implementacja przez skill `roadmap`; ROADMAP: `/config/addons/ha-budget-app/docs/ROADMAP_M38.md`)

- **E0 sondy (bez kodu w Budżecie).**
  (a) Apps Script: `Code.gs` w `/truenas/stacks/faktury-sklepy/apps_script/`. User wkleja kod,
  zatwierdza uprawnienia i wdraża aplikację internetową z tokenem. Szczegóły niżej w „Uwagi E0a”.
  Historia 24 miesięcy idzie w paczkach (limit 6 min na przebieg).
  (b) Próbka: ile maili trafia, ile to faktury, a ile śmieci (regulaminy, oferty) i ile faktur jest tylko
  jako link. Wypisuję tylko liczby i domeny nadawców, bez treści.
  (c) **Pomiar** (skill `pomiar`) odczytu na ~20 PDF-ach: parser kontra LLM, trafność numeru, daty, kwoty
  i NIP-u. GO dla LLM: ≥90% kwot co do grosza.
- **E1 stack `faktury-sklepy`** (skill `stack-deploy`). Pobieranie z Web Appu, cache i stan w `data/`,
  `pdftotext` w obrazie. Reguły dla sklepów z próbki (moduł na sprzedawcę), LLM zapas przez wzorzec
  `budget/suggest/client.py` (schemat bez unii typów, `max_tokens ≥ 1500`, ponowienia 429/502/503).
  Klasyfikacja „to nie faktura” → pomijane i logowane. Dedup po (NIP, numer). Wysyłka wzorcem
  `invoice_feed.py` z mpwik (`/truenas/stacks/mpwik`): odbiornik `sh` z forced command, **nowy klucz**
  ograniczony do `/share/faktury/sklepy` (dopisuje user w Advanced SSH).
- **E2 kontrakt i import w Budżecie.** Opcjonalne pola w kontrakcie: `sprzedawca`, `nip`,
  `pozycje: [{nazwa, kwota}]` (do gwarancji). Migracja `033_invoice_seller.sql`: kolumny `seller`, `seller_nip`,
  tabela `invoice_item` (tylko dodaje). `invoices._invoice` czyta nowe pola; stare źródła bez zmian.
- **E3 dopasowanie wielu sprzedawców.** W `invoice_link.py` źródło `sklepy` ma `Vendor` bez stałego wzorca.
  Wzorzec bierzemy z `seller` faktury (`fold`, słowa ≥4 znaki, słownik aliasów np. „x-kom” → „xkom”).
  Kwota co do grosza. Data płatności w [wystawienie − 7 dni, wystawienie + 3 dni] (przedpłata). Para musi
  być jednoznaczna po obu stronach, resztę wybiera user w karcie transakcji (istniejące `choose/unlink`).
  Źródło `sklepy` nie wchodzi do `forecast.project` ani do kart „nieopłacona/po terminie”.
  Karta „nieodświeżane źródło” (E7a) zostaje.
- **E4 archiwum.** Na ekranie „Faktury” (`routes_invoices.py`): wyszukiwarka po sprzedawcy, numerze
  i pozycji, filtr źródła „Sklepy”. Pozycje faktury widoczne w szczegółach. Szablon zgodny z `DESIGN.md`,
  sprawdzony na 390 px.
- **Wydanie Budżetu** po E4: `simplify` → `code-review` → `release` → weryfikacja przez Ingress.

Wykonawca: E2–E4 przez workery z planów `PLAN_M38_E*.md` (migracja i pieniądze → sonnet-worker), potem
verifier. E0 i E1 (stack, Apps Script) robię sam.

## Ryzyka
- Repo Budżetu jest publiczne: w testach i fixtures tylko neutralne dane, bez prawdziwych faktur, NIP-ów
  i adresów. `Code.gs` nie zawiera tokenu (trzyma go we właściwościach skryptu).
- Token Web Appu w URL może wyciec do logów. Skrypt nie loguje URL-i, a stack loguje tylko liczby.
- Faktury tylko jako link (np. Allegro, wymaga logowania) nie zostaną pobrane: liczba z E0b, poza zakresem M38.
- LLM pomyli kwotę: faktura bez pewnego odczytu (parser i LLM się różnią, brak sumy pozycji) idzie
  z flagą „do sprawdzenia” i bez automatycznego dopasowania.

## Rollback
- Apps Script: wyłączyć wyzwalacz i wdrożenie Web Appu. Etykietę `budzet-pobrane` można usunąć.
- Stack: `docker compose down`, usunąć klucz z Advanced SSH, skasować `/share/faktury/sklepy` (Budżet pomija źródło).
- Budżet: poprzednie wydanie, migracja 033 tylko dodaje.

## Weryfikacja
- E0: liczby z próbki i wynik pomiaru zapisane w ROADMAP_M38.
- E1: `faktury.json` i PDF-y w `/share/faktury/sklepy` (ssh, `ls` tylko do odczytu), log stacku bez treści faktur.
- E2–E4: `pytest --basetemp=/dev/shm`, ruff, mypy. Dev Budżetu (`~/budget_dev`) z odświeżoną kopią księgi:
  ile faktur sklepowych łączy się automatycznie, zero błędnych par na ręcznie sprawdzonej próbce.
- Po wydaniu przez Ingress (Playwright): „Faktury” z filtrem „Sklepy” i wyszukiwaniem, otwierający się PDF,
  faktura w karcie dopasowanej transakcji.

## Status

| Etap | Stan |
|---|---|
| E0a skrypt Google | zrobione 2026-12-04: wdrożony przez usera, serwer łączy się z aplikacją |
| E0b próbka | zrobione 2026-12-04 na części historii (backfill trwa, co godzinę) |
| E0c pomiar odczytu | zrobione 2026-12-04: GO dla LLM (kwoty 20/20, parser 17/20), `docs/POMIAR_M38_odczyt.md` |
| E1 stack | — |
| E2 import | — |
| E3 dopasowanie | — |
| E4 archiwum | — |
| Wydanie | — |

## Uwagi E0a

- Odstępstwo od planu (mniejsze uprawnienia): bez etykiety `budzet-pobrane`. Skrypt ma Gmail tylko do odczytu
  (`gmail.readonly`) i Dysk tylko dla własnych plików (`drive.file`); pobrane maile pamięta `index.json`.
- Furtka to `doPost` (token w treści żądania, nie w adresie).
- Zapytanie obejmuje też „rachunek” i pomija własne maile (`-from:me`).

## Wyniki E0b (częściowe, 2026-12-04)

- Wyszukiwanie: 314 maili z PDF w 24 miesiącach; po drugim przebiegu przetworzone 55 (126 plików, 42 MB).
  Maile o fakturze bez załącznika: 3.
- Maile ze słowem o fakturze i bez załącznika: 3 (żaden z nich nie wygląda na sklep).
- Stan po trzecim odczycie (228 plików, 11 pominiętych jako dublujące inne źródła), heurystyka `sample.py`
  bez weryfikacji ręcznej: 56 faktur, 6 niepewnych, 132 nie-faktury, 20 duplikatów, 1 skan, 2 z hasłem
  lub błędem. NIP w 28 fakturach.
- Decyzja (po uwadze usera, że faktury telekomu przychodzą spod domeny wyglądającej na bankową): nie
  filtrujemy po nadawcy, o przyjęciu decyduje treść PDF. Pomijane tylko źródła już zbierane (media).
  Banki i ubezpieczyciele: tylko odczyt lokalny, nigdy zewnętrzne AI (`LOCAL_ONLY`); w ich plikach
  0 faktur.
- Dla E1: duplikaty plików są częste (dedup po sumie kontrolnej i po numerze; faktura i potwierdzenie
  zapłaty bywają osobno), korekty heurystyka odrzuca (do rozstrzygnięcia).
- Dla E0c: wzorzec ok. 20 faktur czyta Claude (zgoda usera). PDF-y próbki: `~/dev/faktury-spike/pdf`.

## Wyniki E0c i wnioski dla E1

- Pomiar: `docs/POMIAR_M38_odczyt.md`. Kod: `/truenas/stacks/faktury-sklepy/{parser.py,e0c.py}`.
- E1: LLM czyta, parser potwierdza kwotę (zgodne = pewne, inaczej „do sprawdzenia”); walidacja każdego pola
  z LLM; przesiew przed LLM nie może gubić wizualizacji KSeF.
