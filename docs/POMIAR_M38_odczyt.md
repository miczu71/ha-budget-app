# Pomiar M38 E0c — odczyt pól faktur sklepowych

Kontrakt spisany 2026-12-04, przed pierwszym przebiegiem.

## Pytanie i kryterium

Czy z tekstu PDF (`pdftotext -layout`) da się odczytać numer, datę wystawienia, kwotę brutto, NIP i nazwę
sprzedawcy: A) ogólnym parserem regułowym, B) modelem przez freellmapi?

**GO dla B (LLM jako zapas w E1): ≥ 90% kwot zgodnych co do grosza (≥ 18/20).** Pozostałe pola i wariant A
raportowane, bez własnego progu.

## Warianty

Oba dostają ten sam tekst (strony 1–5, do 12 000 znaków).

- A: `parser.py` (reguły ogólne, bez modułów per sklep).
- B: freellmapi, model `auto:text`, schemat JSON, `temperature 0`. Trasę (faktyczny model) zapisuję w wyniku.

## Próbka

Deterministyczna: pliki z próbki E0b o klasie „faktura” lub „niepewne”, bez nadawców tylko lokalnych
i bez duplikatów pliku, w kolejności SHA-256, najwyżej 3 na domenę. Wzorzec: czytam po kolei, do 20 dokumentów
będących fakturą (lub równoważnym rachunkiem sprzedaży z numerem i kwotą). Nie-faktury, proformy i korekty
są odnotowane i zastępowane następnym z kolejki.

## Kolejność

1. Parser napisany bez czytania PDF-ów próbki i zamrożony (SHA-256 zapisany niżej).
2. Spisanie wzorca (czyta Claude, zgoda usera 2026-12-04).
3. Przebiegi A i B. Wynik odpowiedzi jest zamrożony; powtarzam tylko dokumenty bez odpowiedzi.

## Punktacja

- kwota: brutto całego dokumentu (nie „pozostało do zapłaty”), co do grosza, z walutą ze wzorca bez znaczenia;
- numer: równość po usunięciu spacji i ujednoliceniu wielkości liter;
- data wystawienia: ISO;
- NIP / VAT ID sprzedawcy: równość znaków alfanumerycznych bez prefiksu `PL`; brak we wzorcu → oczekiwane puste;
- sprzedawca: odczytana nazwa zawiera słowo kluczowe ze wzorca (bez wielkości liter i polskich znaków).

Dodatkowo (informacyjnie): kwoty, gdy A i B są zgodne (podstawa flagi „do sprawdzenia”), oraz czy B rozpoznaje
nie-faktury odrzucone przy spisywaniu wzorca.

## Komenda

```
cd /truenas/stacks/faktury-sklepy
secret-run freellmapi -- python3 e0c.py llm ~/dev/faktury-spike
python3 e0c.py score ~/dev/faktury-spike
```

Wzorzec i odpowiedzi leżą w `~/dev/faktury-spike/e0c/` (prywatne, poza repo). Tu trafiają tylko liczby.

## Zamrożenie

SHA-256 przed spisaniem wzorca: `parser.py` `cd18df704ca45b86…`, `e0c.py` `95c2c95de763e079…`. Kolejka: 62 kandydatów, 27 po limicie 3 na domenę (16 domen).

## Wyniki (2026-12-04)

Jeden przebieg każdego wariantu, 22 dokumenty (20 faktur, 2 nie-faktury), wszystkie z odpowiedzią.
Log: `~/dev/faktury-spike/e0c/score.log`; odpowiedzi modelu: `e0c/llm.json`.

| Pole | A parser | B LLM |
|---|---|---|
| kwota | 17/20 | **20/20** |
| numer | 16/20 | 20/20 |
| data wystawienia | 16/20 | 17/20 |
| NIP / VAT ID | 16/20 | 20/20 |
| sprzedawca | 9/20 | 20/20 |
| wszystkie pola | 5/20 | 17/20 |

- A i B zgodne co do kwoty: 17, wszystkie 17 poprawne.
- Błędne kwoty A: 3, jeden sprzedawca (cena przed rabatem zamiast sumy).
- Błędne daty B: 3. W każdej pole `data` zawierało zrzut wszystkich pól (właściwa data w środku): schemat
  nie został wyegzekwowany. Punktowane jako błąd.
- Nie-faktury: B rozpoznał 2/2; żadnej faktury nie odrzucił.
- Trasy `auto:text`: po 11 dokumentów dla dwóch modeli (qwen3.8-27b przez Groq, nemotron-3-ultra przez NVIDIA).

## Werdykt

**GO dla LLM** (20/20 kwot ≥ 18/20). Wnioski dla E1:

- LLM jest głównym odczytem dla nieznanych sklepów; parser i reguły per sklep służą jako druga opinia:
  zgodna kwota = pewna, niezgodna albo brak odczytu parsera = „do sprawdzenia”.
- Każde pole z LLM walidować (data musi być ISO; inaczej ponowienie, potem data z parsera).
- Nazwy sprzedawcy z parsera nie używać.
- Ograniczenie próbki: wzorzec spisał Claude, a słowo kluczowe sprzedawcy było dobierane ręcznie;
  16 domen, w większości PDF-y z warstwą tekstową.

## Sprawdzenie heurystyki E0b (poza pomiarem)

Przejrzane nagłówki 28 plików jednego marketplace'u odrzuconych jako „nie faktura”: w większości
informacje od sprzedających i regulaminy. Znaleziony 1 fałszywy negatyw: wizualizacja faktury z KSeF
(„kwota należności ogółem”). E1 nie może odsiewać po tej heurystyce bez reguły dla KSeF.
