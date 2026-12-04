# M37 E7 — wyłączenie starych powiadomień

Decyzje usera 2026-12-04: w pv_roi wyłączyć tylko przypomnienia o terminie płatności (rozbieżności wpłat
i błędy eBOK zostają); przed wyłączeniem karta w dzwonku o nieodświeżanym źródle faktur.

## E7a — Budżet: karta „źródło nie odświeża się”
- `invoices.load` zbiera datę z pola `wygenerowano` każdego wczytanego pliku; `invoices.store` scala je do
  `kv["invoice_feeds"]` (źródło → data). Brak pliku, zły JSON albo brak pola nie kasują wpisu, więc się starzeje.
- `inbox.invoice_stale`: data starsza o ≥ 3 dni → karta `warn` „Faktury <dostawca>: brak nowych danych od
  DD.MM.RRRR”, link `/faktury`. Źródło bez żadnego wpisu nie daje karty.
- Testy, CHANGELOG, DOCS; wydanie Budżetu.

## E7b — pv_roi: opcja `payment_reminders`
- Opcja add-onu (domyślnie `true`, u usera `false`) bramkuje tylko wysyłkę pushy o terminie płatności;
  flagi stanu i pasek płatności bez zmian. Wydanie pv_roi.

## E7c — stack mpwik
- `fetch_billing.py` bez powiadomień (sensory i faktury.json zostają); skill `stack-deploy`.

## Wykonawca
Bez workera (małe zmiany), potem verifier. Rollback: poprzednie wydania; w stacku kopia `*.bak-*`.
