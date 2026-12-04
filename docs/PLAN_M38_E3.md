# M38 E3 — dopasowanie faktur z poczty do płatności

Kontrakt i decyzje: `ROADMAP_M38.md` (sekcje „Uwagi E1” i „Uwagi E2” nadrzędne). Kod w `budget/app/src/budget/`,
testy w `budget/app/tests/`. Bez wydania i bez zmiany wersji.

## Wykonawca (paczka „ryzyko”: pieniądze → sonnet-worker, potem claimcheck i verifier)

**Pliki:** `invoice_link.py`, `ledger.py` (tylko wydzielenie warunku wydatku), `web/templates/_txn_category.html`,
`tests/test_invoice_link.py`; `tests/test_forecast_invoices.py` i `tests/test_inbox_invoices.py` tylko, gdy
dokładasz tam przypadek „poczta poza prognozą/kartami”. Nic więcej.

**Zasada:** zachowanie źródeł `VENDORS` (Tauron, MPWiK) bez żadnej zmiany; istniejące testy przechodzą bez edycji.
Źródło `poczta` nie trafia do `VENDORS`.

**Które faktury z poczty:** `currency == 'PLN'`, kwota > 0, bez płatności.
- automatycznie (`match`): dodatkowo `needs_review = 0`;
- ręcznie (`choices`/`choose`): także `needs_review = 1` (użytkownik sam sprawdza);
- inna albo nieznana waluta: nigdy (ani auto, ani wybór, ani po numerze).

**Wzorce sprzedawcy** (funkcja z `seller` → krotka wzorców):
- `fold(seller)`, tokeny `[A-Z0-9]+(?:-[A-Z0-9]+)*`;
- token bez łącznika: wzorzec, gdy ma ≥4 znaki;
- token z łącznikiem (np. „X-KOM”): wzorce to forma z łącznikiem i sklejona („X-KOM”, „XKOM”), gdy sklejona
  ma ≥4 znaki; części osobno nie są wzorcami;
- pomijane słowa ogólne (formy prawne i branżowe): SPOLKA SPOL POLSKA POLAND
  ODPOWIEDZIALNOSCI AKCYJNA JAWNA CYWILNA LIMITED GMBH SKLEP SKLEPY SHOP STORE ONLINE FIRMA
  PRZEDSIEBIORSTWO HANDLOWE HANDLOWO USLUGOWE USLUGOWY USLUGI GRUPA GROUP CENTRUM CENTER INTERNATIONAL EUROPE
  SERVICE SERVICES COMPANY HOLDING;
- wzorzec pospolity (np. nazwa miejscowości z opisów płatności kartą) pomijany bez listy: jego płatności
  mają więcej niż 10 różnych odbiorców (zmienione po próbie na kopii księgi, zob. ROADMAP „Uwagi E3”);
- aliasy nazwa prawna → marka, słownik w kodzie (klucz: wzorzec z listy powyżej, wartość: dodatkowe wzorce):
  TERG → „MEDIA EXPERT”, „MEDIAEXPERT”; EURONET → „RTV EURO”, „EURO RTV”; MARTINS → „BIEDRONKA”;
- brak sprzedawcy albo żadnego wzorca → faktury nie łączymy i nie proponujemy.

**Płatność wskazuje sprzedawcę:** zaksięgowany wydatek (ten sam warunek co `ledger.expense_where`: BOOK, bez
przelewu własnego, kwota ujemna), którego `fold(description + counterparty_name + merchant)` zawiera wzorzec
**na początku słowa** (przed wzorcem nie stoi litera ani cyfra). Filtrowanie w Pythonie: danych z pliku
źródła **nie wolno** wklejać do SQL (`expense_where` przyjmuje tylko stałe z kodu).

**Dopasowanie** (te same dwa przebiegi i reguła jednoznaczności po obu stronach, wspólne z mediami):
- przebieg po numerze: numer w tytule płatności tego sprzedawcy, przy dowolnej kwocie i dacie;
- przebieg po kwocie: co do grosza (bez opłaty), dzień płatności w
  `[wystawienie − 7 dni, max(wystawienie, termin) + 3 dni]` (bez terminu: termin = wystawienie; bez daty
  wystawienia: tylko po numerze);
- jak w mediach: płatność z numerem którejkolwiek faktury `poczta` nie łączy się po samej kwocie, a faktura
  z numerem w tytułach płatności łączy się tylko po numerze albo ręcznie;
- jedna płatność pasująca do faktury z mediów i z poczty = niejednoznaczna (liczy się wspólna jednoznaczność).

**`unpaid`:** nie zwraca `poczta` (więc brak jej w prognozie i kartach „nowa / po terminie”). Karta
„brak nowych danych” (`inbox.invoice_stale`) zostaje bez zmian. `vendor_series` bez zmian.

**Etykieta przy transakcji:** `Choice.label` to sprzedawca, gdy jest (źródła `VENDORS`: jak dotąd);
w `_txn_category.html` chip wyboru faktury z `needs_review` ma dopisek „ · do sprawdzenia”. Rozwlekła nazwa
sprzedawcy nie może rozpychać chipa na 390 px: etykietę przytnij (`truncate` Jinja, ok. 40 znaków); CSS-u nie ruszaj.

**Seamy testów (TDD):** `invoice_link.match`/`links`/`choices`/`choose`/`unpaid` na bazie w pamięci (pomocnik
`inv` w testach rozszerz o `seller`, `currency`, `needs_review`); funkcja wzorców; trasa edytora transakcji
przez istniejącą fiksturę klienta. Przypadki: para po kwocie z nazwą sprzedawcy w opisie, w kontrahencie
i w merchant; okno −7/+3 (granice i dzień poza); bez terminu; wzorzec w środku słowa nie łączy; „X-KOM”
łączy płatność „XKOM”; alias; same słowa ogólne → brak; dwie płatności / dwie faktury → brak, ale są
w `choices`; needs_review nie łączy się sam, ale da się wybrać; EUR i `""` ani auto, ani `choices`, ani po
numerze; numer w tytule łączy przy innej kwocie; sprzedawca z `'`, `%` i `;` w nazwie nic nie psuje; `unlink`
nie wraca; `unpaid` bez `poczta` także przy statusie nieopłacona; faktura Tauron i poczta nie przeszkadzają sobie.
Dane testowe wyłącznie neutralne i zmyślone (repo PUBLIC): nazwy typu „Testex”, bez realnych sprzedawców i NIP-ów
(wyjątek: klucze słownika aliasów w jednym teście aliasu).

**Wydajność:** kilkaset wolnych faktur i kilka tysięcy płatności; wydatki z bazy czytaj raz na wywołanie
`match`, nie raz na fakturę.

**Test:** w `budget/app`: `BUDGET_OPTIONS_PATH=/nonexistent PYTHONPATH=src /config/addons/ha-budget-app/budget/app/.venv/bin/python -m pytest -q --basetemp=/dev/shm/m38e3 -p no:cacheprovider`,
plus ruff check, ruff format --check i mypy tym samym interpreterem.

**DONE:** opisane zachowanie pokryte testami; cała paczka testów, ruff i mypy zielone — z liczbą testów z pytest.

**NIE RÓB:** wyszukiwarki, filtrów i widoku pozycji (E4), migracji, zmian w `invoices.py`, `forecast.py`,
`inbox.py`, `routes_invoices.py`, zmian wersji i CHANGELOG, commitów.

## Weryfikacja po wylądowaniu (robi rodzic)
Dev `~/budget_dev` na świeżej kopii księgi i aktualnym `/share/faktury/poczta`: liczba faktur PLN, połączonych
automatycznie, do wyboru, bez płatności; ręczny przegląd par (zero błędnych). Na ekran liczby.

## Rollback
`wt drop` przed lądowaniem; po nim `git revert`. Bez migracji; błędne pary kasuje `unlink` w karcie transakcji.
