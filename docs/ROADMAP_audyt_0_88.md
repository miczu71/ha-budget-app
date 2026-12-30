# Roadmap: poprawki po audycie 0.87.1 i „Zdrowie danych” (0.87.2 → 0.88.0)

Audyt 2026-12-30, zakres zatwierdzony: wszystkie poprawki w 4 wydaniach, potem jedna nowa funkcja.

| Etap | Wydanie | Cel | Budżet | Stan |
|---|---|---|---|---|
| E1 | 0.87.2 | liczby i push podsumowania | ok. 45 min | ✅ |
| E2 | 0.87.3 | źródła i zadania w tle | ok. 45 min | ✅ |
| E3 | 0.87.4 | kopie i bezpieczeństwo | ok. 30 min | ✅ |
| E4 | 0.87.5 | drobiazgi | ok. 30 min | ✅ |
| E5 | 0.88.0 | Zdrowie danych | ok. 60 min po wywiadzie | ✅ wydane 0.88.0 |

Stan 2026-12-30: **E1 wydane jako 0.87.2** (`79dceb5`, CI zielone, na żywo sprawdzone /year, /invest,
/loan, /budget, stopka; logi bez ERROR), testy 2465/2465. Następny krok: **E2**.

Znane, świadomie nieruszone po E1: tygodniowe podsumowanie (`summary.upcoming`) nie wymienia zaległych
z poprzedniego miesiąca; stara seria o tych samych warunkach co nowa (z `start_month`) może zniknąć
z minionych miesięcy; trwały błąd usługi powiadomień ponawia się tylko do północy.

Rollback każdego etapu: kopia add-onu z aktualizacji (`backup=true`) i `git revert` commitów etapu.

Repo `/config/addons/ha-budget-app`; ścieżki niżej względem `budget/app/src/budget/`.

E2 (2026-12-30): **wydane jako 0.87.3** (`2c9199f`, CI zielone, testy 2481/2481 przed wydaniem). Na żywo:
wersja 0.87.3, /invest z dzisiejszym odczytem obligacji (EDO 5,35%), konsola i logi bez błędów. Do
sprawdzenia 31.12 po 7:00: brak trwałych błędów źródeł. Błąd DNS o 7:00: w dzisiejszych logach DNS
hosta i AdGuard przekroczone czasy serwerów nadrzędnych (dla poprzednich dni niepotwierdzone); nic nie
zmieniano. Następny krok: **E3**.

Świadomie nieruszone po E2: powtórzony kod pętli w tle (bez wspólnego `run_forever`), dane brokera MQTT
pobierane raz przy starcie; brak testów pętli `Publisher.run`, pętli `scheduler` i pustego kanału RSS.

E3 (2026-12-30): **wydane jako 0.87.4** (`975e5e5`, CI zielone, testy 2493/2493, add-on zaktualizowany
z kopią). Na żywo: wersja 0.87.4 w panelu (przez `ha-addon`), 8 linii logu bez błędów, MQTT połączone.
Kopię `budget.db.pre-NNN` sprawdzają tylko testy (E3 nie ma migracji). `pypdf` 7.4.2 zamiast 6.21.4
(jedna luka załatana dopiero w 7.2.0); na harmonogramie banku tekst identyczny, w regulaminie różnią się
końcowe spacje. CI instaluje teraz `requirements.txt`; test porównuje zainstalowane wersje z obrazem
(`uv.lock` jest poza repo). Pominięty serwer dev z realnymi danymi. Wtyczka playwright była wylogowana
z HA — zrzutu nie ma. Następny krok: **E4**.

E4 (2026-12-30): **wydane jako 0.87.5** (`84d7fd4`, CI zielone, testy 2502/2502, add-on zaktualizowany
z kopią). Na żywo: wersja 0.87.5, /networth, /piggy, /loan i /status odpowiadają, logi bez błędów.
Poziome przewijanie /loan sprawdzone tylko lokalnie (wtyczka playwright wylogowana z HA); nowe parowanie
przelewów na kopii danych dev nie zmienia żadnego powiązania. Osobny przegląd bezpieczeństwa pominięty
(diff dodaje tylko parametryzowany SQL). Następny krok: **E5** (najpierw wywiad).

Świadomie nieruszone po E4: parowanie wpływu w granicach banku (`promo_track.py` `_within_bank`) bez
waluty; rekonstrukcja historii majątku przycina dawną nadpłatę karty do 0 i nie ma testu na dzisiejszą
nadpłatę; `activate_promo` na koncie parkującym, którego rodzic sam stał się parkującym, zgłosi błąd; przy
wielu kartach strażnik limitu sprawdza tylko pierwsze konto karty.

E5 (2026-12-30): kod na main (`f95d85e`, plan `docs/PLAN_audyt_E5.md`), verifier APPROVE, testy
2533/2533, ruff i mypy czyste.

E5 wydane (2026-12-30): po `simplify` i `code-review` (poprawki `1aa564c`) 2543/2543, ruff i mypy czyste, CI
zielone. Na żywo: add-on 0.88.0, tabela źródeł aktualna (blogi „brak odczytu” do pierwszego odczytu),
„odśwież” działa (NBP), kopia bazy (nagłówek SQLite) i CSV pobierają się przez ingress, w logach brak ERROR
i Traceback. 390 px sprawdzone lokalnie na kopii księgi; otwarcie kopii w sqlite pokrywa test.
Roadmapa zamknięta.

0.88.1 (2026-12-30): kwoty w CSV z przecinkiem dziesiętnym.

Po code-review nieruszone: ochrona przed formułą w CSV nie obejmuje
otwarcia z przecinkiem jako separatorem; wiersz banku może być „aktualne” przy niepełnym oknie transakcji
(pokazuje to karta ręcznej synchronizacji); `last_success` i `consecutive_failures` są globalne; po
odświeżeniu pojedynczej części ekran Inwestycje nie przesuwa godziny pobrania.
Z weryfikacji, nieruszone: po aktualizacji blogi (i części
ofert przy starym błędzie) mogą pokazywać „brak odczytu” do pierwszego odczytu; przy `#id` w adresie htmx
może ponownie rozwinąć zwiniętą sekcję. Do sprawdzenia na żywo: `/status#reconcile` z dzwonka, oba
pobrania, 390 px po poprawce CSS strzałki.

## Zasady wykonania (dla wykonawcy po `/clear`)
- Skille: `roadmap` (kopia tego planu → `docs/ROADMAP_audyt_0_88.md`), `addon-conventions`, na każde
  wydanie `simplify` → `code-review` → `release` → weryfikacja na żywo; między etapami `stage-end`.
- Znaleziska z recenzji subagentów najpierw **potwierdzić testem, który pada**, potem poprawiać.
- Release dopiero przy **zielonym CI dla wydawanego SHA** (0.87.0 i 0.87.1 wyszły przy czerwonym).
- Testy: `PYTHONDONTWRITEBYTECODE=1 budget/app/.venv/bin/python -m pytest -q -p no:cacheprovider`.
- Żywy panel: `secret-run ha -- ha-addon budget GET <ścieżka> --text`; przed E1 zapisać liczby z
  `/year`, `/invest`, `/loan`, `/budget` za poprzedni miesiąc do porównania po wydaniu.
- Repo publiczne: tylko syntetyczne dane w testach, bez kwot usera w docs.

## E1: liczby (0.87.2)
1. **/year liczy zakończone serie drugi raz** (potwierdzone przez dwie recenzje): `year.py` `_skip_all`
   pomija tylko serie aktywne i skarbonki → dołożyć `flex._ended_ids(snap)` (`flex.py:313`), także w
   backteście. Naprawia też „Nadwyżki brak” na /invest.
2. **/budget za miniony miesiąc** nie odejmuje serii, która wtedy jeszcze działała (`flex.py:271-295`,
   `424-427`): dla miesiąca M seria zakończona po M liczy się jak aktywna.
3. **Zaległe płatności i wpływy znikają po zmianie miesiąca** (`forecast.py:443-455` `_dues`,
   `year.py` `build`): przenosić niezapłacone terminy z końca poprzedniego miesiąca (do 15 dni).
4. **/loan „niższa o X”** porównuje z modelową pierwszą ratą z długim okresem (`loan_sim.py:134-150`,
   `before[0].payment`; `web/templates/loan.html:119`): porównywać z ratą z harmonogramu banku.
5. **Push podsumowania może przepaść** (`service.py:450-454`, `summary.py:642-653`): `try` na każdą
   wiadomość, ponowienie co godzinę, `ReadTimeout` jak w `_send_pushes`. Tu, bo roczne idzie 1.01.

## E2: źródła i zadania w tle (0.87.3)
1. **Obligacje**: `invest_sources.py:34` daje 404 od końca grudnia. Nowy adres
   `obligacjeskarbowe.pl/oferta`, inny układ: nowy `parse_bonds` (marża z frazy „marża X% + inflacja”,
   nie pierwsza liczba na stronie; fixture syntetyczna). `invest.py`: stare stawki (`fetched_at`) oznaczać
   i nie rekomendować na ich podstawie.
2. **Ponawianie** nieudanych odczytów po 5/15/60 min (o 7:00 codziennie pada DNS; przyczynę po stronie
   sieci sprawdzić osobno w logach hosta/AdGuard, tylko odczyt).
3. **Pętle w tle**: `try` wokół całego obiegu (`service.py:308-310`, `:585`), `add_done_callback` z logiem
   (`__main__.py:78-81`); ponawianie startu MQTT (`__main__.py:52-66`).
4. Puste komunikaty błędów: `str(exc) or type(exc).__name__` (`wibor.py:247`, `promo_watch*.py`,
   `rate_history.py:86`, `invest_sources.py:379`, `invest_blogs.py:297`, `service.py:329`).
5. Odnowienie zgody: łapać `httpx.HTTPError` (`web/routes_bank.py:83-121`).
6. Alarm przy cichej pustce: WIBOR3M bez `stale_days` (ustawić ~10), rankingi/RSS z zerem pozycji.

## E3: kopie i bezpieczeństwo (0.87.4)
1. `budget/config.yaml`: `backup: cold`.
2. Kopia bazy przed migracją (`storage/db.py:48-66`): `conn.backup()` → `/data/budget.db.pre-NNN`, 3 ostatnie.
3. `pypdf` 6.20.0 → ≥6.21.4 (advisory; parsuje PDF-y z sieci); test na fixture'ach PDF.
4. `logging_utils.py`: `websockets` na INFO (DEBUG wypisuje fragment tokenu), redakcja także tracebacków
   i loggerów uvicorn.
5. `ledger.py:68` `COMMIT` w `try`; `routes_import.py:45` CSV >20 MB = błąd, nie cichy ucięty import.
6. `requirements.txt` zgodne z `uv.lock` (dziś testowane inne wersje niż w obrazie).

## E4: drobiazgi (0.87.5)
- `savings.py:202-213` `activate_promo` kasuje `parking_for`.
- `ledger.py:622`: zamiana transakcji CSV→API gubi ręcznego posiadacza karty i `piggy_id`.
- Parowanie przelewów własnych bez sprawdzenia waluty (`ledger.py` `_analyze`).
- `networth.py`: dług karty przez `card.debt_from` (nadpłata dziś pomijana).
- „0/5.00” (`templates/piggy.html:106,182`), „księga -0.00” na /status, LTV w encji ≠ wyliczenie
  z atrybutów, 7 px przewijania w poziomie na /loan (390 px).
- /piggy: podpis, co wchodzi w saldo skarbonki; sprzeczne „do dopisania” vs „odsetki 0,00”.

## E5: Zdrowie danych (0.88.0, nowa funkcja)
Sekcja na `/status` (bez nowej zakładki):
- tabela źródeł (bank per konto, WIBOR/POLSTR, NBP, obligacje, rankingi, RSS, regulaminy): ostatni
  udany odczyt, stan świeże/nieaktualne/błąd, przycisk „odśwież”;
- karta w dzwonku dla źródła nieudanego >3 dni, jednym mechanizmem (dziś ma go tylko część źródeł);
- kopie: data ostatniej kopii przed migracją, **Pobierz kopię bazy** (spójny `conn.backup()`) i
  **Eksport transakcji CSV** (tylko przez ingress; DOCS: plik zawiera dane finansowe);
- uzgodnienia sald zwinięte do OK/rozbieżność zamiast setek wierszy;
- źródło czatu „stan danych” w `ask/sources.py` (zasada: decyzja 24).
Przed kodem krótki wywiad o układzie sekcji i progach świeżości.

## Świadomie poza zakresem
Dzień odsetek 29–31 (`loan.py` `_days360`, niepotwierdzone), święta w `fixing_day`
(zależy od umowy), token na `/calendar.ics`, allowlista użytkowników HA.

## Weryfikacja końcowa
Po każdym wydaniu: CI zielone, `update.budzet_domowy_update` = nowa wersja, stopka panelu, logi bez
ERROR; E1: /year i /invest przeliczone (koniec roku bez zakończonych serii), /budget za
miniony miesiąc odejmuje serię aktywną w tamtym czasie; E2: obligacje z dzisiejszym `fetched_at`, następnego dnia po 7:00 brak trwałych
błędów; E3: po aktualizacji plik `budget.db.pre-*` przy kolejnej migracji (test), CSV-limit testem;
E5: ekran na 390 px bez przewijania w poziomie, pobrana kopia otwiera się w sqlite (test).
