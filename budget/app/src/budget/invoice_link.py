"""Dopasowanie faktur z magazynu (`invoices`) do płatności: media (M37 E4) i poczta (M38 E3).

Płatność to zaksięgowany wydatek w złotych. Automat idzie trzema przebiegami:
1. numer faktury w tytule: u płatności wskazującej dostawcę (media: stałe wzorce z `VENDORS`;
   poczta: wzorce z nazwy sprzedawcy; tylko faktury w złotych bez „do sprawdzenia”) łączy przy
   dowolnej kwocie i dacie; numer z poczty od `MIN_FREE_NUMBER` znaków z cyframi — w dowolnym
   wydatku, gdy zgadza się też kwota (bez warunku daty, także „do sprawdzenia” i obca waluta);
2. kwota u płatności wskazującej dostawcę, w dniach wokół wystawienia i terminu (okna w
   `_in_window`);
3. pośrednik płatności (`INTERMEDIARY`): faktura z poczty w złotych bez kandydatów z 1–2, kwota
   co do grosza w oknie poczty.
Kwota: co do grosza albo ze znaną opłatą dostawcy; faktura z poczty w obcej walucie — w widełkach
`FX_LOW`–`FX_HIGH` wokół przeliczenia po kursie NBP sprzed dnia płatności (bez kursu nie pasuje).
Ręcznie także „do sprawdzenia”, sam dostawca przy dowolnej kwocie (`NEAR` dni od wystawienia)
i sama kwota w oknie bez nazwy sprzedawcy.
Zawsze tylko para jednoznaczna po obu stronach; resztę wybiera użytkownik w karcie transakcji.
Kategorii transakcji nie ruszamy.
"""

from __future__ import annotations

import re
import sqlite3
from collections import Counter
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from functools import cache, lru_cache

from budget import fx, ledger
from budget.normalize import fold
from budget.recurring import series as S
from budget.snapshot import Snapshot

AFTER_DUE = timedelta(days=3)
BEFORE_ISSUE = timedelta(days=7)  # poczta: zakup bywa opłacony przed wystawieniem faktury
AROUND_ISSUE = timedelta(days=3)  # obca waluta: płatność kartą w dniach wokół wystawienia
FX_LOW, FX_HIGH = Decimal("0.99"), Decimal("1.04")  # zapłacone zł / (kwota × kurs NBP)
NEAR = timedelta(days=45)  # ręcznie: płatność dostawcy przy dowolnej kwocie
MAX_BY_NAME = 8
MIN_NUMBER = 6  # krótszego numeru nie szukamy w tytułach
MIN_FREE_NUMBER = 7  # numer z poczty szukany także u płatności bez nazwy sprzedawcy
MAIL = "poczta"  # źródło z wieloma sprzedawcami, poza `VENDORS`
MIN_PATTERN = 4
COMMON_PAYEES = 10  # wzorzec, którego płatności mają więcej różnych odbiorców, jest pospolity
# formy prawne i słowa branżowe: nie wskazują sprzedawcy
_GENERIC_WORDS = (
    "SPOLKA SPOL POLSKA POLAND AKCYJNA JAWNA CYWILNA LIMITED GMBH SKLEP SKLEPY SHOP STORE ONLINE "
    "FIRMA PRZEDSIEBIORSTWO HANDLOWE HANDLOWO USLUGOWE USLUGOWY USLUGI GRUPA GROUP CENTRUM CENTER "
    "INTERNATIONAL EUROPE SERVICE SERVICES COMPANY HOLDING ODDZIAL SIEDZIBA POLSCE"
)
GENERIC = frozenset(_GENERIC_WORDS.split())
# numer poczty złożony tylko z roku i miesiąca (ew. dnia) wygląda w tytule jak data
DATE_LIKE = re.compile(r"(?:\d{1,2} ){1,2}(?:19|20)\d\d|(?:19|20)\d\d(?: \d{1,2}){1,2}")
GENERIC_STEMS = ("ODPOWIEDZ", "OGRANICZ", "KOMANDYT")  # długie człony form spółek, po rdzeniu
ALIASES = {  # wzorzec z nazwy prawnej → marka w opisach płatności
    "TERG": ("MEDIA EXPERT", "MEDIAEXPERT"),
    "EURONET": ("RTV EURO", "EURO RTV"),
    "MARTINS": ("BIEDRONKA",),
    "P4": ("PLAY",),  # krótsze od `MIN_PATTERN`: działa tylko przez alias
    "AUTOBAHNEN": ("ASFINAG",),
}
# poczta: słowo w nazwie sprzedawcy → stała opłata, jak `Vendor.fee`
SELLER_FEES = {"P4": Decimal("1.99")}
INTERMEDIARY = re.compile(r"(?<![A-Z0-9])(?:ALLEGRO(?:PAY)?|PAYPRO|PAYU|PRZELEWY24)(?![A-Z])")
# marki będące zwykłym słowem: własne wyrażenie zamiast samego początku słowa
STRICT = {"PLAY": r"(?<![A-Z0-9])(?<!GOOGLE[ *])PLAY(?![A-Z0-9])"}


@dataclass(frozen=True)
class Vendor:
    label: str
    patterns: tuple[str, ...]  # w tekście wydatku po `fold`
    fee: Decimal | None = None  # stała opłata doliczana do kwoty faktury


VENDORS = {
    "tauron": Vendor("Tauron", ("tauron",), Decimal("1.24")),
    "mpwik": Vendor("MPWiK", ("mpwik", "wodociag")),
}


LABELS = {MAIL: "Z poczty"}  # źródła bez jednego dostawcy


def label(source: str) -> str:
    vendor = VENDORS.get(source)
    return vendor.label if vendor else LABELS.get(source, source.upper())


@dataclass(frozen=True)
class MatchResult:
    linked: int
    ambiguous: int
    unmatched: int


@dataclass(frozen=True)
class Linked:
    invoice_id: int
    source: str
    number: str
    amount: Decimal  # kwota faktury (przelewu)
    diff: Decimal  # zapłacono − kwota faktury
    pdf: bool


@dataclass(frozen=True)
class Choice:
    """Wolna faktura (bez płatności)."""

    id: int
    source: str
    number: str
    issued_on: date | None
    due_on: date | None
    amount: Decimal
    seller: str | None = None
    needs_review: bool = False
    currency: str = "PLN"

    @property
    def label(self) -> str:
        if self.source not in VENDORS and self.seller:
            return self.seller
        return label(self.source)


@dataclass(frozen=True)
class Bill:
    """Faktura do zapłaty (prognoza, M37 E5)."""

    invoice_id: int
    source: str
    due_on: date | None
    amount: Decimal  # do zapłaty

    @property
    def label(self) -> str:
        return label(self.source)


@dataclass(frozen=True)
class _Payment:
    id: int
    day: date | None
    paid: Decimal  # dodatnia
    texts: tuple[str, str]  # opis, kontrahent
    via: bool = False  # przez pośrednika płatności


def _payment(
    txn_id: int,
    day: str | None,
    amount: str,
    description: str | None,
    counterparty: str | None,
    via: bool = False,
) -> _Payment:
    return _Payment(
        int(txn_id),
        date.fromisoformat(day) if day else None,
        -Decimal(amount),
        (description or "", counterparty or ""),
        via,
    )


def _unlinked(conn: sqlite3.Connection, where: str, txn_id: int | None = None) -> list[_Payment]:
    """Wolne wydatki spełniające `where` (stała z `ledger`): wszystkie albo tylko `txn_id`."""
    sql = (
        "SELECT id, coalesce(tx_date, booking_date), amount, description, counterparty_name "
        f"FROM txn WHERE {where} AND currency = 'PLN' "
        "AND id NOT IN (SELECT txn_id FROM txn_invoice)"
    )
    args: tuple[int, ...] = ()
    if txn_id is not None:
        sql, args = f"{sql} AND id = ?", (txn_id,)
    return [_payment(*row) for row in conn.execute(sql, args)]


def seller_patterns(seller: str | None) -> tuple[str, ...]:
    """Wzorce sprzedawcy (po `fold`) z nazwy na fakturze: słowa od 4 znaków bez ogólnych; słowo
    z łącznikiem w formie z łącznikiem i sklejonej; do tego aliasy marek."""
    found: list[str] = []
    tokens = re.findall(r"[A-Z0-9]+(?:-[A-Z0-9]+)*", fold(seller))
    for token in tokens:
        glued = token.replace("-", "")
        if (
            len(glued) >= MIN_PATTERN
            and glued not in GENERIC
            and not glued.startswith(GENERIC_STEMS)
        ):
            found += [token, glued]
    found += [alias for p in (*found, *tokens) for alias in ALIASES.get(p, ())]
    return tuple(dict.fromkeys(found))


def _seller_payments(
    conn: sqlite3.Connection, invoices: list[Choice], txn_id: int | None = None
) -> tuple[dict[int, list[_Payment]], list[_Payment]]:
    """Faktura z poczty → niepołączone płatności wskazujące jej sprzedawcę (wszystkie albo tylko
    `txn_id`): wzorzec na początku słowa, pospolity pomijany; do tego wszystkie niepołączone
    płatności. Nazwy z pliku źródła nie trafiają do SQL — filtrujemy w Pythonie, wydatki czytając
    raz."""
    if not invoices:
        return {}, []
    rows = conn.execute(
        "SELECT id, coalesce(tx_date, booking_date), amount, description, counterparty_name, "
        "merchant, id IN (SELECT txn_id FROM txn_invoice), currency "
        f"FROM txn WHERE {ledger.EXPENSE_WHERE}"
    ).fetchall()
    texts: list[str] = []
    payees: list[str] = []
    wanted: dict[int, _Payment] = {}  # pozycja w `texts` → płatność do połączenia
    for k, (t, day, amount, description, counterparty, merchant, linked, currency) in enumerate(
        rows
    ):
        texts.append(fold(f"{description or ''} {counterparty or ''} {merchant or ''}"))
        payees.append(fold(merchant or counterparty))
        if not linked and currency == "PLN" and (txn_id is None or t == txn_id):
            via = INTERMEDIARY.search(texts[k]) is not None
            wanted[k] = _payment(t, day, amount, description, counterparty, via)
    if not wanted:
        return {i.id: [] for i in invoices}, []

    @cache
    def pointed(pattern: str) -> frozenset[int]:
        if not any(pattern in texts[k] for k in wanted):
            return frozenset()
        start = re.compile(STRICT.get(pattern) or rf"(?<![A-Z0-9]){re.escape(pattern)}")
        hits = [k for k, text in enumerate(texts) if pattern in text and start.search(text)]
        if len({payees[k] for k in hits} - {""}) > COMMON_PAYEES:  # np. nazwa miejscowości
            return frozenset()
        return frozenset(hits)

    out: dict[int, list[_Payment]] = {}
    for i in invoices:
        hits = frozenset().union(*map(pointed, seller_patterns(i.seller)))
        out[i.id] = [wanted[k] for k in sorted(hits & wanted.keys())]
    return out, list(wanted.values())


def _candidates(
    conn: sqlite3.Connection, free: list[Choice], txn_id: int | None = None
) -> tuple[dict[int, list[_Payment]], list[_Payment]]:
    """Faktura → niepołączone płatności jej dostawcy albo sprzedawcy; do tego wszystkie
    niepołączone płatności (puste, gdy brak faktur z poczty)."""
    media = {
        s: _unlinked(conn, ledger.expense_where(VENDORS[s].patterns), txn_id)
        for s in {i.source for i in free} & VENDORS.keys()
    }
    mail, expenses = _seller_payments(conn, [i for i in free if i.source == MAIL], txn_id)
    return {i.id: media[i.source] for i in free if i.source in media} | mail, expenses


def _free(conn: sqlite3.Connection) -> list[Choice]:
    """Faktury do dopasowania: znane źródło albo poczta w znanej walucie, dodatnia kwota, bez
    płatności, bez korekt; od najnowszej."""
    rows = conn.execute(
        "SELECT id, source, number, issued_on, due_on, amount, seller, currency, needs_review "
        "FROM invoice WHERE id NOT IN (SELECT invoice_id FROM txn_invoice) "
        "AND kind != 'korekta' ORDER BY issued_on DESC, id DESC"
    )
    return [
        Choice(
            int(i),
            source,
            number,
            date.fromisoformat(issued) if issued else None,
            date.fromisoformat(due) if due else None,
            Decimal(amount),
            seller,
            bool(review),
            currency,
        )
        for i, source, number, issued, due, amount, seller, currency, review in rows
        if Decimal(amount) > 0 and (source in VENDORS or (source == MAIL and currency))
    ]


def unpaid(conn: sqlite3.Connection) -> list[Bill]:
    """Faktury nieopłacone albo częściowo, z dodatnim „do zapłaty” (każde źródło poza pocztą),
    obecne w pliku źródła; od najstarszego terminu. Sam brak powiązania nie wystarcza. Połączona
    z płatnością zostaje tylko częściowo opłacona, gdy płatność jest mniejsza niż kwota faktury.
    Tylko PLN: inna albo nieznana waluta nie może udawać złotych. Korekty to nie należności."""
    rows = conn.execute(
        "SELECT i.id, i.source, i.due_on, i.due_amount, i.status, i.amount, t.amount "
        "FROM invoice i LEFT JOIN txn_invoice l ON l.invoice_id = i.id "
        "LEFT JOIN txn t ON t.id = l.txn_id "
        "WHERE i.status IN ('nieoplacona', 'czesciowo') AND i.missing_since IS NULL "
        "AND i.currency = 'PLN' AND i.source != ? AND i.kind != 'korekta' "
        "ORDER BY i.due_on, i.id",
        (MAIL,),
    )
    return [
        Bill(int(i), source, date.fromisoformat(due) if due else None, Decimal(due_amount))
        for i, source, due, due_amount, status, amount, paid in rows
        if Decimal(due_amount) > 0
        and (paid is None or (status == "czesciowo" and -Decimal(paid) < Decimal(amount)))
    ]


def vendor_series(snap: Snapshot) -> dict[int, str]:
    """Aktywne serie wydatkowe dostawców: id serii → źródło. Seria, której transakcja ma fakturę
    źródła, a bez tego — której nazwa zawiera wzorzec dostawcy."""
    linked = {
        int(t): str(source)
        for t, source in snap.conn.execute(
            "SELECT l.txn_id, i.source FROM txn_invoice l JOIN invoice i ON i.id = l.invoice_id"
        )
        if source in VENDORS
    }
    members = snap.members()
    out: dict[int, str] = {}
    for s in S.all_series(snap.conn, ("active",)):
        if s.direction != "out":
            continue
        name = fold(s.name)
        found = next(
            (linked[t.id] for t in reversed(members.get(s.id, [])) if t.id in linked),
            None,
        ) or next(
            (src for src, v in VENDORS.items() if any(fold(p) in name for p in v.patterns)),
            None,
        )
        if found:
            out[s.id] = found
    return out


def _number_groups(source: str, number: str) -> list[str]:
    """Grupy znaków numeru szukane w tytułach. Poczta bez końcowego dopisku w nawiasie
    (powtórzony numer u innego sprzedawcy; nazwa w dopisku bywa ucięta w środku nawiasu)."""
    if source == MAIL:
        number = re.sub(r"\s\(.*\)\s*$", "", number)
    return re.findall(r"[^\W_]+", number)


def _number_re(source: str, number: str) -> re.Pattern[str] | None:
    """Numer w tytule: te same grupy znaków, dowolne separatory (bank zmienia `/` na `-`);
    przed i po całości nie stoi litera ani cyfra. Bez numerów poczty wyglądających jak data."""
    groups = _number_groups(source, number)
    if sum(map(len, groups)) < MIN_NUMBER or (
        source == MAIL and DATE_LIKE.fullmatch(" ".join(groups))
    ):
        return None
    body = r"[\W_]*".join(map(re.escape, groups))
    return re.compile(rf"(?<![^\W_]){body}(?![^\W_])", re.IGNORECASE)


def _free_number_re(invoice: Choice) -> re.Pattern[str] | None:
    """Numer na tyle wyraźny, że szukamy go w każdym wydatku: z poczty, od `MIN_FREE_NUMBER`
    znaków, z cyframi."""
    if invoice.source != MAIL:
        return None
    chars = "".join(_number_groups(MAIL, invoice.number))
    if len(chars) < MIN_FREE_NUMBER or not any(c.isdigit() for c in chars):
        return None
    return _number_re(MAIL, invoice.number)


def _names(pattern: re.Pattern[str] | None, payment: _Payment) -> bool:
    return pattern is not None and any(pattern.search(t) for t in payment.texts)


def _in_window(invoice: Choice, payment: _Payment) -> bool:
    """Dzień płatności: od wystawienia do terminu + 3; poczta: od wystawienia − 7 do późniejszej
    z dat (wystawienie, termin) + 3; poczta w obcej walucie: wystawienie ± 3."""
    issued = invoice.issued_on
    if issued is None or payment.day is None:
        return False
    if invoice.source in VENDORS:
        return issued <= payment.day <= (invoice.due_on or issued) + AFTER_DUE
    if invoice.currency != "PLN":
        return abs(payment.day - issued) <= AROUND_ISSUE
    last = max(issued, invoice.due_on or issued)
    return issued - BEFORE_ISSUE <= payment.day <= last + AFTER_DUE


def _amount_fits(invoice: Choice, payment: _Payment, rates: fx.Rates) -> bool:
    """Zgodna kwota i dzień w oknie."""
    return _in_window(invoice, payment) and _same_amount(invoice, payment, rates)


@lru_cache(maxsize=1024)
def _seller_fee(seller: str | None) -> Decimal | None:
    words = re.findall(r"[A-Z0-9]+", fold(seller))
    return next((SELLER_FEES[w] for w in words if w in SELLER_FEES), None)


def _same_amount(invoice: Choice, payment: _Payment, rates: fx.Rates) -> bool:
    """Kwota w złotych co do grosza albo ze znaną opłatą dostawcy; poczta w obcej walucie:
    w widełkach wokół przeliczenia po kursie sprzed dnia płatności."""
    if invoice.currency not in ("PLN", ""):
        if invoice.source != MAIL or payment.day is None:
            return False
        rate = rates.get(invoice.currency, payment.day)
        if rate is None:
            return False
        base = invoice.amount * rate
        return base * FX_LOW <= payment.paid <= base * FX_HIGH
    if payment.paid == invoice.amount:
        return True
    vendor = VENDORS.get(invoice.source)
    fee = vendor.fee if vendor else _seller_fee(invoice.seller)
    return fee is not None and payment.paid == invoice.amount + fee


def _rejected(conn: sqlite3.Connection) -> set[tuple[int, int]]:
    return {
        (int(t), int(i))
        for t, i in conn.execute("SELECT txn_id, invoice_id FROM txn_invoice_reject")
    }


def _link_unique(conn: sqlite3.Connection, found: dict[int, list[int]]) -> dict[int, int]:
    """Łączy pary jednoznaczne po obu stronach (`found`: faktura → transakcje); zwraca
    faktura → transakcja."""
    claims = Counter(t for tids in found.values() for t in tids)
    pairs = {i: tids[0] for i, tids in found.items() if len(tids) == 1 and claims[tids[0]] == 1}
    for invoice_id, txn_id in pairs.items():
        _link(conn, txn_id, invoice_id, "auto")
    return pairs


def match(conn: sqlite3.Connection) -> MatchResult:
    """Trzy przebiegi (numer, kwota, pośrednik). Transakcję otwiera wołający."""
    free = _free(conn)
    payments, expenses = _candidates(conn, free)
    rates = fx.Rates(conn)
    rejected = _rejected(conn)
    # poczta „do sprawdzenia” łączy się sama tylko numerem razem z kwotą
    trusted = [i for i in free if i.source in VENDORS or not i.needs_review]
    by_number: dict[int, list[int]] = {i.id: [] for i in free}
    titled: set[int] = set()  # numer w tytule płatności dostawcy: kwota sama już nie łączy
    for i in trusted:
        pattern = _number_re(i.source, i.number)
        hits = [p.id for p in payments[i.id] if _names(pattern, p) and (p.id, i.id) not in rejected]
        if hits:
            titled.add(i.id)
            if i.source in VENDORS or i.currency == "PLN":  # obca waluta: tylko z kwotą (niżej)
                by_number[i.id] = hits
    for i in free:
        pattern = _free_number_re(i)
        if pattern is None:
            continue
        hits = [
            p.id
            for p in expenses
            if _same_amount(i, p, rates) and _names(pattern, p) and (p.id, i.id) not in rejected
        ]
        by_number[i.id] = list(dict.fromkeys(by_number[i.id] + hits))
    linked = _link_unique(conn, by_number)
    used = set(linked.values())

    # płatność z numerem którejkolwiek faktury dostawcy nie łączy się po samej kwocie
    numbers = [
        (int(n_id), source, _number_re(source, str(n)))
        for n_id, source, n in conn.execute("SELECT id, source, number FROM invoice")
    ]
    fitting = {
        i.id: [
            p.id
            for p in payments[i.id]
            if _amount_fits(i, p, rates)
            and (p.id, i.id) not in rejected
            and not any(_names(n, p) for _, source, n in numbers if source == i.source)
        ]
        for i in trusted
        if i.id not in titled and not by_number[i.id]  # z numerem: tylko numer albo użytkownik
    }
    by_amount = {i: [t for t in tids if t not in used] for i, tids in fitting.items()}
    linked |= _link_unique(conn, by_amount)

    # płatność, o którą ubiegała się faktura w przebiegach 1–2, nie idzie do pośrednika
    claimed = {t for found in (by_number, fitting) for tids in found.values() for t in tids}
    sure = {i.id for i in trusted}
    doubtful = [i for i in free if i.id not in sure]  # „do sprawdzenia”: nie łączy, ale konkuruje
    via = [
        p
        for p in expenses
        if p.via
        and p.id not in claimed
        and not any((p.id, i.id) not in rejected and _amount_fits(i, p, rates) for i in doubtful)
    ]
    by_via = {
        i.id: [
            p.id
            for p in via
            if p.paid == i.amount
            and _in_window(i, p)
            and (p.id, i.id) not in rejected
            and not any(_names(n, p) for n_id, _, n in numbers if n_id != i.id)
        ]
        for i in trusted
        if i.source == MAIL and i.currency == "PLN" and i.id in fitting and not fitting[i.id]
    }
    linked |= _link_unique(conn, by_via)

    used = set(linked.values())
    left = [i.id for i in free if i.id not in linked and (i.id in sure or by_number[i.id])]
    ambiguous = sum(
        1 for i in left if set(by_number[i] + by_amount.get(i, []) + by_via.get(i, [])) - used
    )
    return MatchResult(len(linked), ambiguous, len(left) - ambiguous)


def links(conn: sqlite3.Connection, txn_ids: list[int] | None = None) -> dict[int, Linked]:
    """Transakcja → faktura (wszystkie albo tylko `txn_ids`)."""
    sql = (
        "SELECT l.txn_id, t.amount, i.id, i.source, i.number, i.amount, i.pdf, i.currency "
        "FROM txn_invoice l JOIN txn t ON t.id = l.txn_id JOIN invoice i ON i.id = l.invoice_id"
    )
    args = list(txn_ids or [])
    if txn_ids is not None:
        sql += f" WHERE l.txn_id IN ({','.join('?' * len(args))})"
    return {
        int(t): Linked(
            int(i),
            source,
            number,
            Decimal(amount),
            # po zmianie waluty w pliku źródła różnicy nie da się policzyć
            -Decimal(paid) - Decimal(amount) if currency == "PLN" else Decimal(0),
            bool(pdf),
        )
        for t, paid, i, source, number, amount, pdf, currency in conn.execute(sql, args)
    }


def choices(conn: sqlite3.Connection, txn_id: int) -> list[Choice]:
    """Wolne faktury do tego (niepołączonego) wydatku, bez odrzuconych. Najpierw te, których
    dostawcę albo sprzedawcę płatność wskazuje numerem albo kwotą w oknie. Potem pozostałe tego
    dostawcy wystawione do `NEAR` od płatności (inna kwota albo waluta, spóźnienie): zgodne
    kwotą, potem od najbliższej, najwyżej `MAX_BY_NAME`. Na końcu faktury z poczty pasujące samą
    kwotą w oknie (np. płatność przez pośrednika)."""
    found = _unlinked(conn, ledger.EXPENSE_WHERE, txn_id)
    if not found:
        return []
    expense = found[0]
    free = _free(conn)
    payments, _ = _candidates(conn, free, txn_id)
    rates = fx.Rates(conn)
    rejected = _rejected(conn)
    named: list[Choice] = []
    near: list[tuple[bool, timedelta, Choice]] = []
    by_amount: list[Choice] = []
    for i in free:
        if (txn_id, i.id) in rejected:
            continue
        pattern = _number_re(i.source, i.number)
        mine = payments[i.id]
        gap = abs(expense.day - i.issued_on) if expense.day and i.issued_on else None
        if any(_names(pattern, p) or _amount_fits(i, p, rates) for p in mine) or (
            _same_amount(i, expense, rates) and _names(_free_number_re(i), expense)
        ):
            named.append(i)
        elif mine and gap is not None and gap <= NEAR:
            near.append((not _same_amount(i, expense, rates), gap, i))
        elif i.source == MAIL and _amount_fits(i, expense, rates):
            by_amount.append(i)
    near.sort(key=lambda row: row[:2])
    return named + [i for *_, i in near[:MAX_BY_NAME]] + by_amount


def choose(conn: sqlite3.Connection, txn_id: int, invoice_id: int) -> bool:
    """Ręczny wybór faktury; False, gdy tej faktury nie ma wśród `choices`."""
    if all(c.id != invoice_id for c in choices(conn, txn_id)):
        return False
    _link(conn, txn_id, invoice_id, "chosen")
    return True


def unlink(conn: sqlite3.Connection, txn_id: int) -> None:
    """„To nie ta faktura”: odłącza, zapamiętuje parę i usuwa jej gwarancje (poza odrzuconymi)."""
    row = conn.execute("SELECT invoice_id FROM txn_invoice WHERE txn_id = ?", (txn_id,)).fetchone()
    if row is None:
        return
    conn.execute("DELETE FROM txn_invoice WHERE txn_id = ?", (txn_id,))
    conn.execute("INSERT OR IGNORE INTO txn_invoice_reject VALUES (?, ?)", (txn_id, row[0]))
    conn.execute(
        "DELETE FROM warranty WHERE txn_id = ? AND invoice_id = ? "
        "AND status IN ('proposed', 'active')",
        (txn_id, row[0]),
    )


def _link(conn: sqlite3.Connection, txn_id: int, invoice_id: int, status: str) -> None:
    conn.execute(
        "INSERT INTO txn_invoice (txn_id, invoice_id, status) VALUES (?, ?, ?)",
        (txn_id, invoice_id, status),
    )
