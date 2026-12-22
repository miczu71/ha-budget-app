"""Harmonogram spłaty z banku (M43): PDF „Harmonogram spłaty kredytu” ING → wiersze co do grosza.

Wiersz `Płatność` niesie ratę, kapitał, odsetki i saldo, wiersz `Ub. Ochronne` składkę ubezpieczenia
tego samego dnia. Dane klienta (imię, NRB) z PDF-u nie są czytane ani zapisywane. Dopóki stopa
kredytu zgadza się z PDF-em i nie było późniejszego przeliczenia, harmonogram banku zastępuje
wyliczony (`effective`), a jego kwoty zasilają serie raty i ubezpieczenia (`plans`).
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections import Counter
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from budget import loan, money
from budget.loan import Installment, LoanError
from budget.storage.db import kv_get, kv_set, now_iso

ZERO = money.ZERO
_AMT = r"(\d{1,3}(?: \d{3})*,\d{2})"
_DAY = r"(\d{2}\.\d{2}\.\d{4})"
_PAY = re.compile(rf"^{_DAY} Płatność {_AMT} PLN {_AMT} PLN {_AMT} PLN {_AMT} PLN\s*$", re.M)
_INS = re.compile(rf"^{_DAY} Ub\. Ochronne {_AMT}\s*$", re.M)
_ISSUED = re.compile(rf"Kwota udzielonego kredytu:\s*{_AMT}")
_RATE = re.compile(r"Oprocentowanie:\s*(\d+(?:,\d+)?)\s*%")
_DOC = re.compile(rf"\bData:\s*{_DAY}")
_SIGNED = re.compile(rf"Data zawarcia umowy:\s*{_DAY}")
PENDING = "loan_bank_pending:"


@dataclass(frozen=True)
class Row:
    day: date
    payment: Decimal
    principal: Decimal
    interest: Decimal
    balance: Decimal
    insurance: Decimal = ZERO


@dataclass(frozen=True)
class Bank:
    doc_date: date
    signed: date
    issued: Decimal
    rate: Decimal  # oprocentowanie całkowite, % rocznie
    rows: list[Row]
    insurance_series_id: int | None = None

    def installments(self) -> list[Installment]:
        return [Installment(r.day, r.interest, r.principal, r.balance) for r in self.rows]


def _day(text: str) -> date:
    d, m, y = text.split(".")
    return date(int(y), int(m), int(d))


def _amount(text: str) -> Decimal:
    value = money.parse(text)
    assert value is not None
    return value


def _find(pattern: re.Pattern[str], text: str, what: str) -> re.Match[str]:
    found = pattern.search(text)
    if found is None:
        raise LoanError(f"To nie wygląda na harmonogram spłaty z banku: brak pola „{what}”.")
    return found


def parse(text: str) -> Bank:
    """Tekst PDF-u → `Bank`; błąd `LoanError` z numerem wiersza, gdy kwoty się nie zgadzają."""
    text = text.replace("\xa0", " ")
    issued = _amount(_find(_ISSUED, text, "Kwota udzielonego kredytu").group(1))
    rate = Decimal(_find(_RATE, text, "Oprocentowanie").group(1).replace(",", "."))
    doc = _day(_find(_DOC, text, "Data").group(1))
    signed = _day(_find(_SIGNED, text, "Data zawarcia umowy").group(1))
    insurance: dict[date, Decimal] = {}
    for m in _INS.finditer(text):  # kilka składek jednego dnia sumujemy
        day = _day(m.group(1))
        insurance[day] = insurance.get(day, ZERO) + _amount(m.group(2))
    rows: list[Row] = []
    balance = issued
    for n, m in enumerate(_PAY.finditer(text), 1):
        day = _day(m.group(1))
        payment, principal, interest, after = (_amount(m.group(i)) for i in range(2, 6))
        if rows and day <= rows[-1].day:
            raise LoanError(f"Wiersz {n}: daty rat nie rosną.")
        if payment != principal + interest:
            raise LoanError(f"Wiersz {n}: rata nie jest sumą kapitału i odsetek.")
        if balance - principal != after:
            raise LoanError(f"Wiersz {n}: saldo nie zgadza się z poprzednim i kapitałem.")
        balance = after
        rows.append(Row(day, payment, principal, interest, after, insurance.get(day, ZERO)))
    if not rows:
        raise LoanError("W pliku nie ma żadnych rat (wiersze „Płatność”).")
    if balance != ZERO:
        raise LoanError("Ostatnie saldo harmonogramu nie wynosi zero — plik jest niepełny.")
    if set(insurance) - {r.day for r in rows}:
        raise LoanError("Składka ubezpieczenia w dniu bez raty.")
    return Bank(doc, signed, issued, rate, rows)


def pdf_text(data: bytes) -> str:
    from budget.promo_watch import pdf_text as read  # import leniwy, jak w promo_watch

    try:
        return read(data)
    except Exception as exc:  # pypdf rzuca różne błędy na uszkodzonym pliku
        raise LoanError("Nie udało się odczytać pliku jako PDF.") from exc


def _dump(bank: Bank) -> list[list[str]]:
    """Wiersze jako listy tekstów (JSON w `kv` i w kolumnie `loan_bank.rows`)."""
    return [
        [
            r.day.isoformat(),
            *(str(v) for v in (r.payment, r.principal, r.interest, r.balance, r.insurance)),
        ]
        for r in bank.rows
    ]


def _load_rows(raw: list[list[str]]) -> list[Row]:
    return [Row(date.fromisoformat(d), *(Decimal(v) for v in rest)) for d, *rest in raw]


def stage(conn: sqlite3.Connection, loan_id: int, bank: Bank) -> None:
    """Wynik odczytu czeka na zatwierdzenie w `kv` (PDF nie trafia na dysk)."""
    loan.get(conn, loan_id)
    kv_set(
        conn,
        PENDING + str(loan_id),
        {
            "doc": bank.doc_date.isoformat(),
            "signed": bank.signed.isoformat(),
            "issued": str(bank.issued),
            "rate": str(bank.rate),
            "rows": _dump(bank),
        },
    )


def staged(conn: sqlite3.Connection, loan_id: int) -> Bank | None:
    raw = kv_get(conn, PENDING + str(loan_id))
    if not raw:
        return None
    return Bank(
        date.fromisoformat(raw["doc"]),
        date.fromisoformat(raw["signed"]),
        Decimal(raw["issued"]),
        Decimal(raw["rate"]),
        _load_rows(raw["rows"]),
    )


def discard(conn: sqlite3.Connection, loan_id: int) -> None:
    kv_set(conn, PENDING + str(loan_id), None)


def saved(conn: sqlite3.Connection, loan_id: int) -> Bank | None:
    r = conn.execute("SELECT * FROM loan_bank WHERE loan_id = ?", (loan_id,)).fetchone()
    if r is None:
        return None
    rows = _load_rows(json.loads(r["rows"]))
    return Bank(
        date.fromisoformat(r["doc_date"]),
        rows[0].day,
        Decimal("0"),
        Decimal(r["rate"]),
        rows,
        r["insurance_series_id"],
    )


@dataclass(frozen=True)
class Changes:
    """Parametry kredytu, które zatwierdzenie ustawi (stan na dziś wg harmonogramu banku)."""

    principal: Decimal
    principal_date: date
    reference_rate: Decimal
    installment: Decimal
    last_payment_date: date
    payment_day: int
    first_payment_date: date | None


def changes(lo: loan.Loan, bank: Bank, today: date) -> Changes:
    paid = [r for r in bank.rows if r.day <= today]
    principal, start = (paid[-1].balance, paid[-1].day) if paid else (bank.issued, bank.signed)
    ahead = [r for r in bank.rows if r.day > start]
    # rata równa = najczęstsza; pierwszy (łamany okres) i ostatni (domknięcie) wiersz bywają inne
    typical = ahead[1:-1] or ahead
    level = Counter(r.payment for r in typical).most_common(1)[0][0] if ahead else ZERO
    # dzień raty = najczęstszy dzień miesiąca; pierwsza rata na innym dniu zostaje do wyliczenia
    day = Counter(r.day.day for r in bank.rows).most_common(1)[0][0]
    first = ahead[0].day if ahead and ahead[0].day.day == day else None
    return Changes(
        principal,
        start,
        loan.trim_rate(bank.rate - lo.margin),
        level,
        bank.rows[-1].day,
        day,
        first,
    )


def apply(
    conn: sqlite3.Connection, loan_id: int, bank: Bank, insurance_series_id: int | None, today: date
) -> None:
    """Zapis harmonogramu i korekta kredytu; wołający otwiera transakcję."""
    lo = loan.get(conn, loan_id)
    c = changes(lo, bank, today)
    loan.save(
        conn,
        loan_id=loan_id,
        name=lo.name,
        principal=str(c.principal),
        principal_date=c.principal_date.isoformat(),
        reference_rate=str(c.reference_rate),
        margin=str(lo.margin),
        installment_kind=lo.installment_kind,
        last_payment_date=c.last_payment_date.isoformat(),
        payment_day=str(c.payment_day),
        installment=str(c.installment),
        rate_reset_date=lo.rate_reset_date.isoformat() if lo.rate_reset_date else None,
        reference_index=lo.reference_index,
        reset_months=str(lo.reset_months),
        day_count=lo.day_count,
        round_installment=lo.round_installment,
        first_payment_date=c.first_payment_date.isoformat() if c.first_payment_date else None,
    )
    conn.execute(
        "INSERT INTO loan_bank (loan_id, doc_date, rate, insurance_series_id, rows, imported_at)"
        " VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (loan_id) DO UPDATE SET"
        " doc_date = excluded.doc_date,"
        " rate = excluded.rate, insurance_series_id = excluded.insurance_series_id,"
        " rows = excluded.rows, imported_at = excluded.imported_at",
        (
            loan_id,
            bank.doc_date.isoformat(),
            str(bank.rate),
            insurance_series_id,
            json.dumps(_dump(bank)),
            now_iso(),
        ),
    )
    discard(conn, loan_id)


def current(conn: sqlite3.Connection, lo: loan.Loan) -> Bank | None:
    """Harmonogram banku, jeśli wciąż obowiązuje: stopa kredytu bez zmian i brak późniejszego
    przeliczenia (po zmianie stopy bank wystawia nowy harmonogram)."""
    bank = saved(conn, lo.id)
    if bank is None or lo.rate != loan.trim_rate(bank.rate):
        return None
    if any(r.reset > bank.doc_date for r in loan.reprices(conn, lo.id)):
        return None
    return bank


def effective(conn: sqlite3.Connection, lo: loan.Loan) -> list[Installment]:
    """Harmonogram do pokazania i planów: bankowy, gdy obowiązuje, inaczej wyliczony."""
    bank = current(conn, lo)
    if bank is None:
        return loan.schedule(lo)
    return [i for i in bank.installments() if i.day > lo.principal_date]


def plans(conn: sqlite3.Connection) -> dict[int, dict[date, Decimal]]:
    """Plany miesięczne serii ubezpieczenia z harmonogramów banku."""
    out: dict[int, dict[date, Decimal]] = {}
    for lo in loan.all_loans(conn):
        bank = current(conn, lo)
        if bank and bank.insurance_series_id is not None:
            out[bank.insurance_series_id] = {
                r.day.replace(day=1): r.insurance for r in bank.rows if r.insurance > ZERO
            }
    return out
