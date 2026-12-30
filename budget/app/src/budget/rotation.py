"""Rekomendacja „dokąd przelać” (M32 E4): zostań na Velobanku vs przelej na konto oszczędnościowe.

Tylko liczy i podpowiada — Budżet niczego nie przelewa. Stopy Velobanku pochodzą z monitora
regulaminu (`promo_watch_velo.rates`; None = wstrzymana, wtedy brak rekomendacji), saldo z księgi
kont banku Velobank, konta docelowe z `savings` poza samym Velobankiem. Konto Millennium bez
trwającej promocji liczy się ze stawką edycji Profit z `promo_watch`, o ile da się do niej
przystąpić w dniu końca Velo. Pieniądze jako `Decimal`.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, replace
from datetime import date, timedelta
from decimal import Decimal

from budget import ledger, money, promo_track, promo_watch, promo_watch_velo, savings

WINDOW_DAYS = 14  # rekomendacja w tylu ostatnich dniach promocji
MIN_GAIN = Decimal(1)  # zysk netto poniżej tej kwoty (zł) nie jest wart przelewu
DEFAULT_HORIZON = 30  # dni, gdy konto docelowe nie ma przyszłego końca promocji
STALE_DAYS = 7  # starsza migawka salda (np. wygasła zgoda) nie jest podstawą przelewu
VELO_BANK = "%velo%"  # nazwa banku (ASPSP z Enable Banking) na koncie w księdze, bez wielkości
VELO_NAME = "velo"  # wzorzec nazwy banku edycji użytkownika (promo_track), bez wielkości liter
MILLENNIUM_CODE = "1160"  # początek numeru rozliczeniowego Millennium (NRB, znaki 3–6)
BALANCE_TYPES = ("ITAV", "ITBD", "CLAV", "CLBD")  # preferowane typy salda


@dataclass(frozen=True)
class Recommendation:
    amount: Decimal  # ile przelać (zł)
    account: str  # nazwa konta docelowego
    gain: Decimal  # zysk netto względem pozostania na Velobanku (zł)
    days_left: int  # dni do końca promocji Velobanku
    ends_by: date
    rate: Decimal  # stopa efektywna konta docelowego (% rocznie)
    base_rate: Decimal  # stopa bazowa Velobanku po promocji
    horizon: int  # dni, za które policzono zysk
    velo_rate: Decimal = money.ZERO  # stopa Velobanku do końca promocji
    from_user: bool = False  # koniec promocji z edycji wpisanej przez użytkownika
    edition: int | None = None  # edycja Profit do aktywowania wpłatą; None = konto gotowe
    window_from: date | None = None  # początek prognozy badania sald następnej edycji

    @property
    def text(self) -> str:
        end, when = f"{self.ends_by:%d.%m}", f"{self.ends_by:%d.%m}"
        if not self.from_user:
            end, when = f"najpóźniej do {end}", f"najpóźniej {when}"
        parts = [
            f"Promocja Velobanku kończy się {end}.",
            f"Przelej {money.pl(self.amount, 'PLN')} na {self.account} {when} — do tego dnia "
            f"Velobank płaci {money.pl(self.velo_rate)}% (przy spełnionym warunku transakcji).",
            f"Potem {money.pl(self.rate)}% zamiast {money.pl(self.base_rate)}%: zysk netto ok. "
            f"{money.pl(self.gain, 'PLN')} w {self.horizon} dni.",
        ]
        if self.edition is not None:
            parts.append(
                f"Pierwsza wpłata uruchamia edycję {self.edition} Profit; premia wymaga "
                "5 płatności kartą/BLIK-iem w każdym miesiącu."
            )
        if self.window_from is not None:
            parts.append(f"Przed oknem badania sald (od {self.window_from:%d.%m}) zabierz środki.")
        parts.append("Przelej sam — Budżet nie przelewa.")
        return " ".join(parts)


def velo_balance(conn: sqlite3.Connection, today: date) -> Decimal:
    """Saldo kont Velobanku powiązanych z kontami oszczędnościowymi (po numerze) z ostatnich
    migawek; ZERO bez salda. Migawka starsza niż `STALE_DAYS` dni nie liczy się.

    Tylko powiązane z kontem oszczędnościowym: ROR z wpływami to środki na bieżące wydatki,
    nie do przelania.
    """
    linked = {savings.linked_ledger_id(conn, a) for a in savings.all_accounts(conn)} - {None}
    total = money.ZERO
    rows = conn.execute("SELECT id FROM account WHERE bank LIKE ?", (VELO_BANK,)).fetchall()
    for row in rows:
        if row["id"] not in linked:
            continue
        snaps = ledger.latest_balances(conn, row["id"])
        kind = next((t for t in BALANCE_TYPES if t in snaps), None)
        if kind is None:
            continue
        age = (today - date.fromisoformat(snaps[kind]["fetched_at"][:10])).days
        if age <= STALE_DAYS:
            total += Decimal(snaps[kind]["amount"])
    return total


def _candidate(
    acc: savings.Account,
    balance: Decimal,
    offer: promo_watch_velo.Offer,
    today: date,
    ends: date,
    from_user: bool = False,
) -> Recommendation | None:
    base = Decimal(str(offer.base_rate))
    promo = acc.promo_days_left(ends) is not None  # czy stopa promocyjna dotrwa do przelewu
    rate = acc.promo_rate if promo else acc.base_rate
    if rate is None or rate <= base:
        return None
    amount = balance
    if promo and acc.promo_limit:
        amount = min(amount, acc.promo_limit)
    amount = amount.quantize(money.CENT)
    if amount <= 0:
        return None
    horizon = DEFAULT_HORIZON
    if promo and acc.promo_until is not None and acc.promo_until > ends:
        horizon = (acc.promo_until - ends).days
    gross = amount * (rate - base) / 100 / 365 * horizon
    gain = savings.net(gross)
    if gain < MIN_GAIN:
        return None
    return Recommendation(
        amount,
        acc.name,
        gain,
        (ends - today).days,
        ends,
        rate,
        base,
        horizon,
        Decimal(str(offer.promo_rate)),
        from_user,
    )


def _profit(
    acc: savings.Account, ed: promo_watch.Edition | None, ends: date
) -> tuple[savings.Account, int, date | None] | None:
    """Konto Millennium tak, jak będzie po wpłacie w `ends`: (konto ze stawką edycji, numer
    edycji, początek okna badania sald); None, gdy nie ma do czego przystąpić."""
    if (
        acc.account_number[2:6] != MILLENNIUM_CODE or acc.promo_days_left(ends) is not None
    ):  # trwająca promocja blokuje nową
        return None
    if ed is None or ed.rate is None or not ed.start <= ends <= ed.deadline:
        return None
    until = ends + timedelta(days=ed.days - 1)
    window = ed.window()[0]
    if ends < window <= until:  # środki trzeba wyjąć przed badaniem, więc zysk tylko do niego
        until, cut = window - timedelta(days=1), window
    else:
        cut = None
    promo = replace(
        acc,
        promo_rate=Decimal(str(ed.rate)),
        promo_limit=savings.PROMO_FUNDS_MAX,
        promo_until=until,
    )
    return promo, ed.number, cut


def recommend(
    conn: sqlite3.Connection, today: date, savings_ids: AbstractSet[int] | None = None
) -> Recommendation | None:
    """Najlepsze konto docelowe w ostatnich 14 dniach promocji Velobanku; None, gdy edycja
    wstrzymana, poza oknem, brak salda albo zysk < 1 zł. `savings_ids` jak w `promo_track.tracks`.
    """
    offer = promo_watch_velo.rates(conn)
    if offer is None:
        return None
    edition = promo_track.active_for_bank(conn, VELO_NAME, today, savings_ids)
    ends = edition.end if edition else offer.ends_by()
    if not 0 <= (ends - today).days <= WINDOW_DAYS:
        return None
    balance = velo_balance(conn, today)
    if balance <= 0:
        return None
    watch = promo_watch.load(conn)
    profit = watch.edition if watch else None
    found: list[Recommendation] = []
    for acc in savings.all_accounts(conn):
        if VELO_NAME in (savings.ledger_bank(conn, acc) or "").lower():
            continue  # źródło nie jest celem
        new = _profit(acc, profit, ends)
        rec = _candidate(new[0] if new else acc, balance, offer, today, ends, edition is not None)
        if rec is None:
            continue
        if new:
            rec = replace(rec, edition=new[1], window_from=new[2])
        found.append(rec)
    return max(found, key=lambda r: r.gain, default=None)
