# M37 — magazyn faktur w Budżecie (plan po wywiadzie 2026-12-04)

## Context
Budżet ma zbierać faktury za media (Tauron, MPWiK, kolejne) z PDF-ami, pokazywać je na ekranie „Faktury”,
przy transakcji płatności, w prognozie „Do wypłaty” i w dzwonku. Faktury Tauronu zostają w pv_roi, które
je eksportuje, tak jak Zakupy eksportują paragony. Decyzje usera:
- Tauron: pv_roi pisze plik do `/share`, tak jak `budget_feed.py` w Zakupach (bez HTTP).
- MPWiK: skrypt na TrueNAS pobiera **pełne PDF-y** i wysyła je z JSON-em po SSH. Ma własny klucz, ograniczony
  do `/share/faktury/mpwik`.
- Przeglądarka: lista z filtrem i podglądem PDF obu źródeł. Budżet serwuje PDF prosto z `/share`
  (tylko odczyt), a w bazie trzyma metadane i historię.
- Push MPWiK i przypomnienia pv_roi wyłączamy po wdrożeniu dzwonka (ostatni etap).

Podsumowanie: z wyniku korzysta user w Budżecie (Ingress). Automatycznie dzieją się eksport ze źródeł,
import przy sync, dopasowanie, prognoza i dzwonek. Za zgodą usera: dopisanie klucza do Advanced SSH
i wyłączenie starych powiadomień. Sukces: ostatnie płatności obu dostawców mają fakturę z PDF-em,
nieopłacona faktura jest w „Do wypłaty”, a dzwonek zgadza się ze statusami.

## Kontrakt źródła (wspólny)
`/share/faktury/<zrodlo>/faktury.json`, zapis atomowy (`.tmp` + rename):
`{"zrodlo","wygenerowano","faktury":[{numer, data_wystawienia, kwota, termin_platnosci, do_zaplaty,
status: oplacona|nieoplacona|czesciowo|w_toku, brutto?, okres_od?, okres_do?, pdf?}]}`, a obok PDF-y `<pdf>`.
Nazwa PDF jest oczyszczona (`[A-Za-z0-9._-]+\.pdf`), bo numery faktur mają `/`. Budżet sprawdza basename
i to, czy ścieżka po resolve zostaje w katalogu źródła (path traversal). Brak pliku albo zły JSON:
źródło jest cicho pomijane i nic nie znika z tabeli.

`kwota` i `do_zaplaty` to kwota przelewu; `brutto` (opcjonalne) to kwota z faktury, gdy się różni
(depozyt prosumencki). `termin_platnosci` może być `null` (noty).

## Status

| Etap | Stan |
|---|---|
| E0 sondy | zrobione 2026-12-04 (a, b, c) |
| E1 eksport pv_roi | zrobione: pv_roi `f40ba35` (lokalnie), 1686 passed, verifier APPROVE |
| E1-release | zrobione 2026-12-04: pv_roi **0.63.0** (release v0.63.0, ha-config `a64d451`), zainstalowane i sprawdzone na żywo |
| E2 MPWiK | zrobione 2026-12-04: klucz w Advanced SSH, PDF-y i faktury.json wysłane na host |
| E3 magazyn | zrobione 2026-12-04: `deb96e3`, 1513 passed, ruff i mypy czyste, verifier APPROVE |
| E4 | zrobione 2026-12-04: `2dfb156` + poprawka układu na telefonie, 1565 passed, ruff i mypy czyste, verifier APPROVE |
| E5 | zrobione 2026-12-04: `a567bcd`, 1599 passed, ruff i mypy czyste, verifier APPROVE |
| E6 | zrobione 2026-12-04: karty faktur w dzwonku, 1606 passed, ruff i mypy czyste, verifier APPROVE (`c7ba049`); wydane w 0.78.0 |
| E6-release | zrobione 2026-12-04: **0.78.0** (`f9b24d7`), CI zielone, 1639 passed, zainstalowane i sprawdzone przez Ingress |
| E7a | Budżet **0.79.0** (`512f601`): karta o nieodświeżanym źródle; 1645 passed; zainstalowane, przez Ingress `/`, `/faktury`, `/inbox` 200, bez karty (źródła świeże) |
| E7b | zrobione 2026-12-04: pv_roi **0.64.0** (opcja `payment_reminders`), 1696 passed, zainstalowane; opcja ustawiona na `false` |
| E7c | zrobione 2026-12-04: `fetch_billing.py` bez pushy o fakturach, obraz mpwik przebudowany; verifier APPROVE (E7b, E7c) |

**Roadmapa zamknięta 2026-12-04.**

## Wyniki E0

- **(a) MPWiK:** `GET /frontend-api/v1/podmioty/<p>/faktury/<id_faktury>/pdf` → `{istnieje, dostepny}`;
  przy `dostepny=false` powtórzyć po kilku sekundach, potem
  `GET /frontend-api/v1/podmioty/<p>/faktura/<id_faktury>/tresc-pdf` → `application/pdf` (~600 KB).
  Rekord faktury ma `id_faktury` i `pdf: bool`.
- **(b) transport:** na hoście HA nie ma `rrsync` ani `sftp-server`, więc forced command to jednolinijkowy
  odbiornik `sh` (`<nazwa> <bajty>`, treść na stdin, zapis atomowy, tylko `*.pdf` i `faktury.json`).
  Przetestowany lokalnie (traversal, glob, urwany przesył). Klucz leży poza repo stacków.
  Obraz mpwik ma `ssh`, nie ma `rsync`.
- **(c) Tauron:** źródłem prawdy jest lista dokumentów eBOK (`GetDocuments`: sygnatura, data wystawienia,
  brutto, termin, status), nie `invoices.json` (rekordy miesięczne, kilka na dokument, bez dat).
  Brutto z eBOK zawiera część pokrytą depozytem: kwota przelewu = `amount_due_pln` rekordu
  rozliczeniowego, gdy `amount_due_pln + deposit_used_pln == brutto`; inaczej brutto.
  Ujemne i zerowe dokumenty: `do_zaplaty = 0`. Część starszych dokumentów nie ma rekordu ani PDF —
  eksport dociąga PDF z `pdf_url` w czasie synchronizacji.

## Etapy (commity; ROADMAP w `/config/addons/ha-budget-app/docs/ROADMAP_M37.md`, plany etapów `docs/PLAN_M37_E*.md`)

- **E0: sondy, bez kodu.** (a) API eBOK MPWiK: endpoint PDF faktury. Sonda przez `docker compose run`
  z `mpwik_client`, wypisuje tylko klucze i status, bez tokenów. (b) Advanced SSH: czy wpis
  `restrict,command="…"` w `authorized_keys` działa, i ścieżka `/share` na hoście. Test robi user,
  bo dopisuje klucz. (c) Mapowanie pól pv_roi (`invoice_store`, `ebok_payment_state`) na kontrakt,
  w tym faktury ujemne i korekty. Wynik idzie do ROADMAP. Gdy (a) albo (b) zawiedzie, staję i pytam.
- **E1: eksport z pv_roi** (`/home/claude/dev/pv_roi_tracker` ↔ `/config/addons/pv_roi_tracker`).
  Nowy `invoice_feed.py` (wzorzec `ha-lidl-app/.../budget_feed.py:58,91`) wołany po `ebok_sync`
  (`main.py:822-916`), po uploadzie i usunięciu faktury oraz przy starcie. Kopiuje PDF z `/data/pdfs`.
  Status bierze z `ebok_payment_state`. Testy na neutralnych danych. **Osobne wydanie pv_roi**
  (inne repo, checklista `feedback_pv_roi_release_checklist`).
- **E2: MPWiK, PDF-y i wysyłka** (`/truenas/stacks/mpwik`, skill `stack-deploy`). `mpwik_client`
  pobiera PDF, `fetch_billing.py` buduje `dane/faktury/faktury.json` i dociąga brakujące PDF-y.
  Nowy krok `push_faktury` (rsync/scp kluczem z `~/.secrets`/wolumenu stacku) w `run.sh`.
  Encja `sensor.mpwik_*` zostaje. Klucz w Advanced SSH dopisuje user.
- **E3: magazyn w Budżecie.** Migracja `032_invoice.sql`: `invoice` (PK źródło+numer, daty, kwota,
  do_zaplaty, status, okres, pdf, first_seen, updated_at). `invoices.py` ładuje
  `/share/faktury/*/faktury.json` w `service.py` obok `link_lidl` (`service.py:147`, start
  `__main__.py:50`). Trasa `GET /faktury/<id>/pdf` z kontrolą ścieżki.
- **E4: przeglądarka i transakcja.** Ekran „Faktury”: `routes_invoices.py`, wpis w `nav_layout.TABS`,
  szablon z listą, filtrem źródła i statusu oraz PDF w `<iframe>`/linku. Dopasowanie wzorem
  `lidl_link.match/choose/unlink`: kwota co do grosza, data w [wystawienie, termin+3 dni], wzorzec
  dostawcy w opisie, dokładnie jeden kandydat. Tabele `txn_invoice` i `txn_invoice_reject` w tej samej
  lub następnej migracji. Link „faktura” w `_txn_category.html` obok paragonu.
- **E5: prognoza.** W `forecast.project` (`forecast.py:291`) nieopłacona i niedopasowana faktura
  z `do_zaplaty > 0` jest pozycją na `termin_platnosci`. Zastępuje szacunek serii dostawcy w tym okresie.
  Ujemne faktury i korekty nie wchodzą do prognozy.
- **E6: dzwonek.** Dostawcy w `inbox.PROVIDERS` (`inbox.py:629`): „Nowa faktura” i „Faktura po terminie”
  (bez `w_toku`). **Wydanie Budżetu** po E6: `simplify` → `code-review` → `release` → weryfikacja
  przez Ingress.
- **E7: wyłączenie starych powiadomień.** Push w `fetch_billing.py:136` (stack), przypomnienia pv_roi
  (`main.py:374,820`). Najpierw szukam opcji w konfiguracji add-onu, bez niej robię małe wydanie pv_roi.

Wykonawca: etapy E1, E3–E6 mają ≥5 edycji, więc dostają sekcję **Wykonawca** w `PLAN_M37_E*.md`
(haiku-worker; migracje i pieniądze to „ryzyko”, czyli sonnet-worker), potem verifier. E0, E2 i E7
robię sam (stack i sondy).

## Rollback
- pv_roi: poprzednia wersja add-onu. Plik w `/share/faktury/tauron` można usunąć, Budżet go pomija.
- Stack mpwik: `git` w truenas-config i poprzedni obraz. Klucz usuwa się z authorized_keys.
- Budżet: poprzednie wydanie. Migracja 032 tylko dodaje tabele (bez down, stare wersje je ignorują).

## Ryzyka
- Klucz SSH z kontenera do roota HA: wymagane `restrict` + forced command, inaczej stop (E0b).
- Numery faktur i płatnika nie trafiają do testów ani fixtures (repo publiczne).
- Płatność spoza księgi: `do_zaplaty = 0` ze źródła oznacza „opłacona poza księgą”.

## Weryfikacja
- Każdy etap kodu: `pytest` (Budżet z `--basetemp=/dev/shm`), ruff, mypy.
- E1/E2: na żywo plik i PDF-y w `/share/faktury/<źródło>` (ssh read-only `ls`).
- Dev Budżetu (`~/budget_dev`): kopia księgi i podstawiony `/share`, dopasowanie do historycznych płatności.
- Po wydaniu przez Ingress (Playwright): ekran „Faktury” z oboma źródłami i otwierającym się PDF-em,
  ostatnia płatność MPWiK i Tauronu z fakturą, „Do wypłaty” i dzwonek zgodne ze statusami.

## Uwagi po E1/E2

- E1, nieblokujące (verifier): nieudane pobrania PDF zjadają limit 15 na przebieg; `invoice_feed` ma
  status OK także przy `pdf_failed > 0`; `EbokLoginBlocked` przy PDF zastępuje wynik joba.
- E2: kwota przelewu MPWiK to surowe `do_zaplaty` (bywa wyższe od `brutto` o odsetki). Wysyłka jest
  w `invoice_feed.py` wołanym z `fetch_billing.py` (zamiast kroku w `run.sh`). Cache i stan wysyłki:
  `data/mpwik/faktury` (`pushed.json`; usunięcie = ponowna wysyłka). Rollback: kopie
  `*.bak-20261204-0757` w stacku i obraz `mpwik-mpwik:pre-faktury`.

## Uwagi po wydaniu pv_roi 0.63.0

- Weryfikacja: 1694 testy (23 pominięte). Na żywo po „Pobierz brakujące z eBOK”: komplet faktur z PDF-ami, bez błędów, `ebok_documents.json` nie trafia do `/share`,
  konsola UI bez błędów.
- **Do rozstrzygnięcia przed E4 (zapytać usera):** płatności przez bramkę różnią się od `kwota` o stałą
  opłatę, a numer dokumentu bywa w tytule przelewu (z `-` zamiast `/`). Sama „kwota co do grosza” nie
  wystarcza; rekomendacja: najpierw numer z tytułu, bez niego kwota albo znana opłata przy jednym kandydacie.
- Kopia księgi w `~/budget_dev/prod` kończy się 2026-10-02: przed E4 odświeżyć.
- Zgłoszone, nienaprawione (błędy sprzed M37 w pv_roi): pętla pobierania w `ebok_sync` łapie
  `EbokLoginBlocked` przez `except Exception`; `_invoice_train` gubi PDF stuba; uszkodzony
  `ebok_payment_state.json` czyta się po cichu jako `{}`.

## Uwagi po E0b i E3

- E0b: klucz dopisany 2026-12-04 przez Claude na polecenie usera (opcja `ssh.authorized_keys` Advanced SSH,
  restart tylko tego add-onu). Sprawdzone: dowolna komenda, złe rozszerzenie, `../` i urwany przesył są
  odrzucane, bez plików `.part`. Rollback: usunąć linię `mpwik-faktury` z opcji i zrestartować add-on.
- E3: `invoice` ma liczbowe `id` i `UNIQUE (source, number)` (numery z `/` nie nadają się do URL).
  Trasa `GET /faktury/<id>/pdf`; ekran „Faktury” i nawigacja dopiero w E4. Bez wpisu w CHANGELOG (przy wydaniu).
- E3, nieblokujące: `id > 2^63` w trasie dałoby 500; przy symlinku wewnątrz katalogu nazwa pliku w
  nagłówku pochodzi z celu dowiązania.
- Dla E6: pierwszy import doda wiele faktur z tym samym `first_seen` — „Nowa faktura” nie może ich
  wszystkich zgłosić.

## Uwagi po E4

- Reguła (user): numer w tytule łączy przy dowolnej kwocie; faktura z kandydatami po numerze nie wchodzi
  do przebiegu kwotowego. Sprawdzone na kopii księgi; ponowny przebieg nic nie zmienia.
- Część faktur nie ma płatności (np. sprzed początku księgi). E5: do prognozy tylko
  nieopłacone (`do_zaplaty > 0`), nigdy sam brak powiązania.
- Panel dev (desktop i 390 px): `/faktury` i Transakcje bez błędów konsoli i przewijania w bok.
- Do sprawdzenia przy wydaniu: otwieranie PDF (`target="_blank"`) przez Ingress, zwłaszcza w aplikacji
  HA Companion na telefonie (może otworzyć przeglądarkę bez sesji Ingress).
- Nieblokujące: dopasowanie rusza przy sync i starcie (nie po imporcie CSV); `DESIGN.md` (nawigacja) bez
  „Faktur” — dopisać przy wydaniu razem z CHANGELOG.

## Uwagi po E5

- Próba na kopii księgi (sztuczna nieopłacona faktura): szacunek serii Tauronu znika, faktura wchodzi na
  termin, saldo w dniu wypłaty różni się dokładnie o różnicę kwot. Serie dostawców rozpoznane obie.
  Kafelek na 390 px i desktopie bez błędów konsoli i przewijania w bok.
- Świadome skutki reguł: faktura z terminem po wypłacie usuwa szacunek i sama nie wchodzi; zaksięgowana,
  ale niepołączona płatność przy fakturze nadal nieopłaconej w źródle liczy się drugi raz.
- Nowy atrybut `invoices_before` w encji prognozy: dopisać w CHANGELOG przy wydaniu.

## Uwagi po E6

- Karty z `invoice_link.unpaid` (jedna na fakturę); `first_seen` niepotrzebne: faktury opłacone
  przy pierwszym imporcie nie dają kart.

## Wydanie po E6 — stan i przegląd (2026-12-04)

`simplify` zrobiony (`14212f2`; po nim 111 testów dotkniętych modułów i ruff czyste, pełny pytest
i mypy do powtórzenia). Przeglądy na `v0.77.2..HEAD` zrobione (code-review high, silent-failure,
testy, security): nic blokującego w testach i security; code-review miał uwagi „important” (niżej).

Poprawione 2026-12-04 (`65d2b00`, `d14e73c`; plan `PLAN_M37_E6R.md`): 1639 passed, ruff i mypy czyste,
verifier: W1 APPROVE, W2 odrzucona tylko za linię w `test_sessions.py` (zaakceptowana: test migracji tego
wymaga). Wszystkie 8 pozycji przeglądu; decyzja usera: faktura `czesciowo` z wpłatą mniejszą niż kwota
zostaje w prognozie i dzwonku. Prywatność (decyzja usera): statystyki z księgi usunięte z docs, niewypchnięte
commity przepisane; to, co było już publiczne, zostaje tylko w historii.

Uwagi po poprawkach: faktura znikająca ze źródła nadal może się dopasować do płatności; brak testu
„częściowo ze skarbonki i zdjęta z salda”; pusta poprawna lista oznacza wszystkie faktury źródła.

Nieblokujące, do raportu wydania: stary/zniknięty eksport źródła bez sygnału (`wygenerowano` ignorowane;
rozważyć kartę w dzwonku przed E7), wadliwe pola opcjonalne po cichu `NULL` i nadpisują bazę, ubogie logi
(`pdf_path`, pominięte pozycje), błąd importu tylko w logu, brak wyboru faktury przy płatności z podziałem.

## Weryfikacja na żywo 0.78.0 (2026-12-04)

- Ingress, desktop i 390 px: `/`, `/faktury` (z filtrem), Transakcje, dzwonek: 200, bez przewijania w bok i błędów
  konsoli. Oba źródła na liście, PDF Tauronu i MPWiK: 200 `application/pdf`. Trzy ostatnie płatności obu dostawców
  mają fakturę z PDF. Brak kart i pozycji w „Do wypłaty” zgodny ze statusami (nic nieopłaconego). Log add-onu:
  import i dopasowanie bez błędów.
- Niesprawdzone: otwarcie PDF (`target="_blank"`) w aplikacji HA Companion (user na telefonie); atrybut encji
  `invoices_before`.
- Lokalna gałąź `backup/m37-pre-privacy` (sprzed przepisania commitów): nie pushować; skasować po zamknięciu M37.

## E7 — decyzje i stan (2026-12-04)

- User: w pv_roi wyłączyć tylko przypomnienia o terminie (rozbieżności wpłat i błędy eBOK zostają);
  przed wyłączeniem karta w dzwonku o martwym źródle. Plan: `PLAN_M37_E7.md`.
- E7a: simplify bez poprawek, verifier APPROVE, code-review: 1 nit (wycofane źródło zostawia kartę;
  można ją usunąć z dzwonka, bez zmian). Próba na kopii księgi: karta po 10 dniach dla obu źródeł.
- E7b: 1696 passed, 23 skipped; code-review bez uwag. Po instalacji ustawić `payment_reminders: false`
  (restart tylko pv_roi). Starszy błąd, nieruszony: w `run.sh` `.monthly_notify // "true"` zamienia
  `false` na `true`.
- pv_roi: startowy eksport odświeża `wygenerowano` ze starych danych (restart maskuje ciszę eBOK;
  błędy eBOK mają własny push).

## Zamknięcie (E7b, E7c, 2026-12-04)

- pv_roi 0.64.0 na żywo: UI wczytuje dane, `PAYMENT_REMINDERS=false` w kontenerze, MQTT połączone, log po
  restarcie bez błędów. Samo logowanie do eBOK po restarcie nie wystąpiło w logu (najbliższy job).
- E7c: nowy obraz sprawdzony (import, zgodność pliku, publikacja trzech sensorów na atrapie). `up -d` z kontenera
  nie przeszło (`.env` pod ścieżką hosta); bezczynny `mpwik-client` został na starym obrazie, nocne zadanie używa
  `compose run`, więc bierze nowy. Rollback: `fetch_billing.py.bak-20261204-0950`, obraz `mpwik-mpwik:pre-e7c`.
- Do sprawdzenia po nocnym przebiegu: `Billing uploaded` w `mpwik.log` i brak starych pushy.
- Otwarte u usera: PDF faktury w aplikacji HA Companion. Starszy błąd pv_roi (nienaprawiony): `run.sh`
  `.monthly_notify // "true"` zamienia `false` na `true`.
- Sierota: `dane/billing_last.json` w stacku mpwik.
