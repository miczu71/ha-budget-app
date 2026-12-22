"""Kredyt hipoteczny wpisany ręcznie (M9 E1, decyzja 28).

Stan = kapitał na dzień + stopa (stawka referencyjna + marża). Harmonogram liczy add-on przy stałej
bieżącej stopie: odsetki za okres = kapitał × stopa × dni / podstawa (30E360: pełny miesiąc =
stopa / 12; ACT365: rzeczywiste dni / 365), rata równa z wzoru annuitetowego (stopa / 12) albo
wpisana z banku, rata malejąca = stała część kapitału. Ostatnia rata wypada w dniu końca kredytu
i domyka saldo. Bank liczy co do grosza inaczej — stąd ręczna korekta kapitału, stopy i raty.
"""

from __future__ import annotations

import calendar
import math
import re
import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import date
from decimal import ROUND_CEILING, ROUND_HALF_UP, Decimal, InvalidOperation

from budget import money
from budget.recurring import series as S
from budget.recurring.series import Series
from budget.spending import shift_months
from budget.storage.db import now_iso

ZERO = money.ZERO
KINDS = {"equal": "równe", "decreasing": "malejące"}
DRIFT = Decimal("0.01")  # rata w księdze różna od harmonogramu o więcej niż 1% → dzwonek
RESET_MONTHS = 3  # co tyle miesięcy bank zmienia oprocentowanie (WIBOR 3M)
INDEXES = {"WIBOR3M": "WIBOR 3M", "POLSTR1M": "POLSTR 1M"}
RESET_CHOICES = {"3": "co 3 miesiące", "1": "co miesiąc"}
DAY_COUNTS = {"30E360": "30/360", "ACT365": "rzeczywiste dni/365"}
ROUNDINGS = {"0.01": "do grosza", "1": "w górę do pełnej złotówki"}
# domyślne wg wskaźnika: cykl zmiany, liczenie dni, zaokrąglenie raty
CONVENTIONS = {"WIBOR3M": ("3", "30E360", "0.01"), "POLSTR1M": ("1", "ACT365", "1")}
RATE_STEP = Decimal("0.00001")  # stopy do 5 miejsc po przecinku
DRIFT_DAYS = 7  # rata z księgi należy do wiersza harmonogramu najwyżej tyle dni od jego dnia


class LoanError(ValueError):
    pass


@dataclass(frozen=True)
class Loan:
    id: int
    name: str
    principal: Decimal
    principal_date: date
    reference_rate: Decimal  # % rocznie
    margin: Decimal  # % rocznie
    installment_kind: str  # "equal" | "decreasing"
    last_payment_date: date
    payment_day: int
    series_id: int | None = None
    installment: Decimal | None = None  # rata równa wg banku; None = ze wzoru annuitetowego
    rate_reset_date: date | None = None  # dzień ostatniej zmiany oprocentowania
    reference_index: str = "WIBOR3M"  # klucz `INDEXES`
    reset_months: int = RESET_MONTHS
    day_count: str = "30E360"  # klucz `DAY_COUNTS`
    round_installment: str = "0.01"  # klucz `ROUNDINGS`
    first_payment_date: date | None = None  # None = najbliższy dzień raty po `principal_date`
    compare_loan_id: int | None = None  # poprzedni kredyt do porównania odsetek
    # punkt startu porównania (kapitał, jego dzień, pierwsza rata), stały od włączenia
    compare_principal: Decimal | None = None
    compare_principal_date: date | None = None
    compare_first_payment_date: date | None = None

    @property
    def rate(self) -> Decimal:
        return trim_rate(self.reference_rate + self.margin)

    @property
    def auto_reprice(self) -> bool:
        """Add-on sam przelicza kredyt po zmianie stopy (POLSTR 1M z datą zmiany)."""
        return self.rate_reset_date is not None and self.reference_index == "POLSTR1M"


@dataclass(frozen=True)
class Installment:
    day: date
    interest: Decimal
    principal: Decimal
    balance: Decimal  # kapitał po racie (i po nadpłacie miesięcznej)
    extra: Decimal = ZERO  # nadpłata miesięczna dołożona do raty (scenariusz)
    # rata równa obowiązująca w tym wierszu; `payment` bywa inny (łamany okres, domknięcie)
    level: Decimal | None = None

    @property
    def payment(self) -> Decimal:
        return self.interest + self.principal


@dataclass(frozen=True)
class Summary:
    principal: Decimal  # kapitał na dziś wg harmonogramu (po ostatniej racie do dziś)
    installment: Decimal  # najbliższa rata
    count: int
    payoff: date | None
    interest_left: Decimal


@dataclass(frozen=True)
class Reprice:
    """Ślad automatycznego przeliczenia w dniu zmiany stopy (M41 E3b)."""

    reset: date  # dzień zmiany; od niego liczy się nowy kapitał
    quote_day: date
    old_principal: Decimal
    old_principal_date: date
    old_rate: Decimal  # stawka referencyjna, % rocznie
    old_installment: Decimal | None
    old_first_payment_date: date | None
    margin: Decimal  # i dalej: warunki z chwili przeliczenia
    installment_kind: str
    last_payment_date: date
    payment_day: int
    day_count: str
    round_installment: str
    principal: Decimal
    rate: Decimal  # nowa stawka referencyjna
    paid: Installment  # rata zapłacona w dniu zmiany


def _row(r: sqlite3.Row) -> Loan:
    return Loan(
        id=r["id"],
        name=r["name"],
        principal=Decimal(r["principal"]),
        principal_date=date.fromisoformat(r["principal_date"]),
        reference_rate=Decimal(r["reference_rate"]),
        margin=Decimal(r["margin"]),
        installment_kind=r["installment_kind"],
        last_payment_date=date.fromisoformat(r["last_payment_date"]),
        payment_day=r["payment_day"],
        series_id=r["series_id"],
        installment=Decimal(r["installment"]) if r["installment"] else None,
        rate_reset_date=date.fromisoformat(r["rate_reset_date"]) if r["rate_reset_date"] else None,
        reference_index=r["reference_index"],
        reset_months=r["reset_months"],
        day_count=r["day_count"],
        round_installment=r["round_installment"],
        first_payment_date=(
            date.fromisoformat(r["first_payment_date"]) if r["first_payment_date"] else None
        ),
        compare_loan_id=r["compare_loan_id"],
        compare_principal=Decimal(r["compare_principal"]) if r["compare_principal"] else None,
        compare_principal_date=(
            date.fromisoformat(r["compare_principal_date"]) if r["compare_principal_date"] else None
        ),
        compare_first_payment_date=(
            date.fromisoformat(r["compare_first_payment_date"])
            if r["compare_first_payment_date"]
            else None
        ),
    )


def all_loans(conn: sqlite3.Connection) -> list[Loan]:
    return [
        _row(r) for r in conn.execute("SELECT * FROM loan WHERE archived_at IS NULL ORDER BY name")
    ]


def archived_loans(conn: sqlite3.Connection) -> list[Loan]:
    return [
        _row(r)
        for r in conn.execute("SELECT * FROM loan WHERE archived_at IS NOT NULL ORDER BY name")
    ]


def get(conn: sqlite3.Connection, loan_id: int) -> Loan:
    row = conn.execute("SELECT * FROM loan WHERE id = ?", (loan_id,)).fetchone()
    if row is None:
        raise LoanError("Nie ma takiego kredytu.")
    return _row(row)


def _date(value: str | None, message: str) -> date:
    try:
        return date.fromisoformat(value or "")
    except ValueError as exc:
        raise LoanError(message) from exc


def trim_rate(rate: Decimal) -> Decimal:
    """Zapis stopy: co najmniej 2 miejsca po przecinku, bez zbędnych zer dalej (4.20, 3.12345)."""
    short = rate.normalize()
    exponent = short.as_tuple().exponent
    return rate.quantize(money.CENT) if isinstance(exponent, int) and exponent > -2 else short


def fmt_rate(rate: Decimal) -> str:
    """Stopa do tekstu: zapis jak `trim_rate`, z przecinkiem dziesiętnym."""
    return str(trim_rate(rate)).replace(".", ",")


def parse_percent(value: str | None, what: str, *, allow_negative: bool = False) -> Decimal:
    """Stopa roczna w procentach, np. 5,8 albo 1,7; WIBOR/WIRON może być ujemny tylko jawnie."""
    text = (value or "").strip().replace("\xa0", "").replace(" ", "").replace(",", ".")
    try:
        rate = Decimal(text).quantize(RATE_STEP, ROUND_HALF_UP)  # "money.parse" ucina do groszy
    except InvalidOperation:
        rate = None
    low = Decimal(-10) if allow_negative else ZERO
    if rate is None or not rate.is_finite() or rate < low or rate > 50:
        raise LoanError(f"Podaj {what} w procentach, np. 5,8 albo 1,7.")
    return trim_rate(rate + ZERO)  # `+ ZERO` zamienia -0 na 0


def _choice(value: str | None, default: str, allowed: dict[str, str], what: str) -> str:
    chosen = value or default
    if chosen not in allowed:
        raise LoanError(f"Wybierz {what} z listy.")
    return chosen


def save(
    conn: sqlite3.Connection,
    *,
    loan_id: int | None,
    name: str,
    principal: str | None,
    principal_date: str | None,
    reference_rate: str | None,
    margin: str | None,
    installment_kind: str,
    last_payment_date: str | None,
    payment_day: str | None,
    installment: str | None = None,
    rate_reset_date: str | None = None,
    reference_index: str | None = None,
    reset_months: str | None = None,
    day_count: str | None = None,
    round_installment: str | None = None,
    first_payment_date: str | None = None,
    compare_loan_id: str | None = None,
) -> int:
    """Nowy kredyt (`loan_id` None) albo zmiana; nowy kapitał na nowy dzień to korekta.
    `compare_loan_id`: pusty = bez porównania, None (brak pola) = przy zmianie zostaje jak było."""
    clean = " ".join(name.split())[:40]
    if not clean:
        raise LoanError("Podaj nazwę kredytu.")
    try:
        capital = money.parse(principal)
    except money.AmountError:
        capital = None
    if capital is None or capital <= ZERO:
        raise LoanError("Podaj kapitał do spłaty większy od zera.")
    start = _date(principal_date, "Podaj datę, na którą jest podany kapitał.")
    end = _date(last_payment_date, "Podaj datę ostatniej raty.")
    if end <= start:
        raise LoanError("Data ostatniej raty musi być po dacie kapitału.")
    if installment_kind not in KINDS:
        raise LoanError("Wybierz rodzaj rat: równe albo malejące.")
    try:
        day = int(payment_day or "")
    except ValueError:
        day = 0
    if not 1 <= day <= 31:
        raise LoanError("Podaj dzień raty (1–31).")
    first = None
    if first_payment_date:
        first = _date(first_payment_date, "Podaj datę pierwszej raty albo zostaw puste.")
        # korekta kapitału po pierwszej racie: niezmieniona data z formularza jest już nieaktualna
        if (
            first <= start
            and loan_id is not None
            and get(conn, loan_id).first_payment_date == first
        ):
            first = None
    if first:
        if first <= start:
            raise LoanError("Pierwsza rata musi być po dacie kapitału.")
        if first > end:
            raise LoanError("Pierwsza rata nie może być po ostatniej racie.")
        if first != end and first.day != min(day, calendar.monthrange(first.year, first.month)[1]):
            raise LoanError("Pierwsza rata musi wypadać w dniu raty.")
    fixed = None
    if installment and installment.strip():
        try:
            fixed = money.parse(installment)
        except money.AmountError:
            fixed = None
        if fixed is None or fixed <= ZERO:
            raise LoanError("Podaj ratę z banku większą od zera albo zostaw puste.")
    reset = _date(rate_reset_date, "Podaj datę zmiany oprocentowania.") if rate_reset_date else None
    index = _choice(reference_index, "WIBOR3M", INDEXES, "wskaźnik")
    # przeliczenie zamyka okres ratą z dnia zmiany (`Loan.auto_reprice`)
    if index == "POLSTR1M" and reset and reset.day != day:
        raise LoanError("Data zmiany oprocentowania POLSTR 1M musi wypadać w dniu raty.")
    months_default, days_default, round_default = CONVENTIONS[index]
    previous = None if loan_id is None else get(conn, loan_id)
    compare = None
    if compare_loan_id is None:
        if previous:
            compare = previous.compare_loan_id
    elif compare_loan_id:
        # `isdigit` przepuszcza np. „²”, a 19 i więcej cyfr może przekroczyć zakres SQLite
        compare = int(compare_loan_id) if re.fullmatch("[0-9]{1,18}", compare_loan_id) else None
        if compare is not None and compare == loan_id:
            raise LoanError("Nie można porównać kredytu z samym sobą.")
        if compare not in {lo.id for lo in archived_loans(conn)}:
            raise LoanError("Wybierz kredyt do porównania z listy.")
    origin: tuple[Decimal | None, date | None, date | None] = (None, None, None)
    if compare is not None:
        if previous and previous.compare_loan_id == compare:
            origin = (
                previous.compare_principal,
                previous.compare_principal_date,
                previous.compare_first_payment_date,
            )
        else:
            origin = (capital, start, first)
            trail = [] if loan_id is None else reprices(conn, loan_id)
            # po ręcznej korekcie kapitał nie wynika ze śladów: porównanie liczy od niej
            if trail and follows(
                trail, (trail[0].old_principal, trail[0].old_principal_date), (capital, start)
            ):
                origin = (
                    trail[0].old_principal,
                    trail[0].old_principal_date,
                    trail[0].old_first_payment_date,
                )
    values = (
        clean,
        str(capital),
        start.isoformat(),
        str(
            parse_percent(reference_rate, "stawkę referencyjną (WIBOR/POLSTR)", allow_negative=True)
        ),
        str(parse_percent(margin, "marżę")),
        installment_kind,
        end.isoformat(),
        day,
        str(fixed) if fixed else None,
        reset.isoformat() if reset else None,
        index,
        int(_choice(reset_months, months_default, RESET_CHOICES, "cykl zmiany stopy")),
        _choice(day_count, days_default, DAY_COUNTS, "liczenie dni"),
        _choice(round_installment, round_default, ROUNDINGS, "zaokrąglenie raty"),
        first.isoformat() if first else None,
        compare,
        str(origin[0]) if origin[0] is not None else None,
        origin[1].isoformat() if origin[1] else None,
        origin[2].isoformat() if origin[2] else None,
    )
    try:
        if loan_id is None:
            return conn.execute(
                "INSERT INTO loan (name, principal, principal_date, reference_rate, margin,"
                " installment_kind, last_payment_date, payment_day, installment,"
                " rate_reset_date, reference_index, reset_months, day_count, round_installment,"
                " first_payment_date, compare_loan_id, compare_principal,"
                " compare_principal_date, compare_first_payment_date, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (*values, now_iso()),
            ).lastrowid  # type: ignore[return-value]
        conn.execute(
            "UPDATE loan SET name = ?, principal = ?, principal_date = ?, reference_rate = ?,"
            " margin = ?, installment_kind = ?, last_payment_date = ?, payment_day = ?,"
            " installment = ?, rate_reset_date = ?, reference_index = ?, reset_months = ?,"
            " day_count = ?, round_installment = ?, first_payment_date = ?, compare_loan_id = ?,"
            " compare_principal = ?, compare_principal_date = ?, compare_first_payment_date = ?"
            " WHERE id = ?",
            (*values, loan_id),
        )
        return loan_id
    except sqlite3.IntegrityError as exc:
        raise LoanError("Kredyt o tej nazwie już jest.") from exc


def set_compared_reset(conn: sqlite3.Connection, loan_id: int, value: str | None) -> None:
    """Dzień zmiany oprocentowania kredytu, z którym porównuje `loan_id`: zarchiwizowanego nie da
    się edytować formularzem, a bez tej daty nie ma porównania."""
    compared = get(conn, loan_id).compare_loan_id
    if compared is None:
        raise LoanError("Ten kredyt nie ma wskazanego porównania.")
    old = get(conn, compared)
    day = _date(value, "Podaj datę zmiany oprocentowania.")
    if old.reference_index == "POLSTR1M" and day.day != old.payment_day:
        raise LoanError("Data zmiany oprocentowania POLSTR 1M musi wypadać w dniu raty.")
    conn.execute("UPDATE loan SET rate_reset_date = ? WHERE id = ?", (day.isoformat(), compared))


def archive(conn: sqlite3.Connection, loan_id: int) -> None:
    get(conn, loan_id)
    conn.execute("UPDATE loan SET archived_at = ? WHERE id = ?", (now_iso(), loan_id))


def payment_dates(after: date, last: date, payment_day: int) -> list[date]:
    """Dni rat po `after` (bez tego dnia) do miesiąca `last` włącznie; dzień raty przycięty do
    długości miesiąca (31 → 28/29/30); w miesiącu `last` rata wypada dokładnie w dniu `last`."""
    out: list[date] = []
    y, m = after.year, after.month
    while (y, m) <= (last.year, last.month):
        d = (
            last
            if (y, m) == (last.year, last.month)
            else date(y, m, min(payment_day, calendar.monthrange(y, m)[1]))
        )
        if d > after:
            out.append(d)
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return out


def resets(anchor: date, today: date, months: int = RESET_MONTHS) -> tuple[date, date]:
    """Ostatnia zmiana oprocentowania (najpóźniej `today`) i następna; cykl co `months` od
    `anchor`, więc wystarczy znać jedną datę zmiany."""
    k = ((today.year - anchor.year) * 12 + today.month - anchor.month) // months
    if shift_months(anchor, k * months) > today:
        k -= 1
    return shift_months(anchor, k * months), shift_months(anchor, (k + 1) * months)


def _days360(a: date, b: date) -> int:
    """Dni między datami wg 30E/360 (dzień 31 liczony jak 30)."""
    return 360 * (b.year - a.year) + 30 * (b.month - a.month) + min(b.day, 30) - min(a.day, 30)


def _days(day_count: str, a: date, b: date) -> int:
    return (b - a).days if day_count == "ACT365" else _days360(a, b)


def _full_period(prev: date, day: date, payment_day: int) -> bool:
    """Czy okres do `day` zaczął się w dniu raty miesiąc wcześniej (inaczej jest łamany)."""
    before = shift_months(day.replace(day=1), -1)
    last = calendar.monthrange(before.year, before.month)[1]
    return prev == before.replace(day=min(payment_day, last))


def _annuity(principal: Decimal, rate: Decimal, n: int, rounding: str = "0.01") -> Decimal:
    """Rata równa: P·r / (1 − (1+r)^−n), r = stopa/12 (przy stopie 0 po prostu P/n). `rounding`
    "1": w górę do pełnej złotówki."""
    r = rate / 100 / 12
    raw = principal / n if r == 0 else principal * r / (1 - (1 + r) ** -n)
    if rounding == "1":
        return raw.quantize(Decimal(1), ROUND_CEILING).quantize(money.CENT)
    return raw.quantize(money.CENT, ROUND_HALF_UP)


@dataclass(frozen=True)
class Scenario:
    """Zmiany względem harmonogramu: nadpłata dziś i co miesiąc, WIBOR/marża od daty."""

    lump: Decimal = ZERO  # nadpłata jednorazowa dziś
    monthly: Decimal = ZERO  # nadpłata dokładana do każdej raty
    variant: str = "shorten"  # po nadpłacie: "shorten" (krótszy okres) | "lower" (niższa rata)
    wibor_delta: Decimal = ZERO  # zmiana stawki referencyjnej, p.p.
    wibor_from: date | None = None  # od kiedy (None = od dziś)
    margin: Decimal | None = None  # nowa marża, % (None = bez zmiany)
    margin_from: date | None = None

    def rate(self, lo: Loan, day: date, today: date) -> Decimal:
        ref = lo.reference_rate
        if self.wibor_delta and day >= (self.wibor_from or today):
            ref += self.wibor_delta
        margin = lo.margin
        if self.margin is not None and day >= (self.margin_from or today):
            margin = self.margin
        return ref + margin


def _nper(balance: Decimal, rate: Decimal, level: Decimal) -> int | None:
    """Ile rat równych `level` spłaci `balance` przy stopie `rate` (None: nie pokrywa odsetek)."""
    r = float(rate) / 100 / 12
    if r == 0:
        return max(1, math.ceil(balance / level))
    x = 1 - float(balance) * r / float(level)
    return None if x <= 0 else max(1, math.ceil(-math.log(x) / math.log(1 + r)))


def run(
    lo: Loan,
    balance: Decimal,
    prev: date,
    today: date,
    scen: Scenario | None = None,
    seed: Installment | None = None,
) -> list[Installment]:
    """Raty po `prev` dla kapitału `balance` na dzień `today` (≥ `prev`): nadpłata dziś dzieli
    pierwszy okres odsetkowy na przed i po niej. `seed` = rata z harmonogramu bazowego, żeby
    przebieg bez zmian dawał te same kwoty; rata jest przeliczana przy zmianie stopy i nadpłacie."""
    scen = scen or Scenario()
    days = payment_dates(prev, lo.last_payment_date, lo.payment_day)
    if lo.first_payment_date:
        days = [d for d in days if d >= lo.first_payment_date]
    equal = lo.installment_kind == "equal"
    n_left, prev_rate = len(days), lo.rate
    level = seed.level if seed and equal else lo.installment if equal else None
    basis = 365 if lo.day_count == "ACT365" else 360
    part = seed.principal if seed and not equal else None
    out: list[Installment] = []

    def reprice(rate: Decimal) -> None:
        nonlocal level, part
        if equal:
            level = _annuity(balance, rate, n_left, lo.round_installment)
        else:
            part = (balance / n_left).quantize(money.CENT, ROUND_HALF_UP)

    def overpay(amount: Decimal, rate: Decimal) -> None:
        nonlocal balance, n_left
        balance -= amount
        if balance <= ZERO or n_left <= 1:
            return
        if scen.variant == "lower":
            reprice(rate)
        elif equal and level:
            n_left = min(n_left, _nper(balance, rate, level) or n_left)
        elif part:
            n_left = min(n_left, max(1, math.ceil(balance / part)))

    for i, day in enumerate(days):
        if balance <= ZERO:
            break
        # WIBOR 3M: stopa z dnia raty za cały okres; POLSTR 1M: z dnia, w którym okres się zaczął
        rate = scen.rate(lo, prev if lo.reference_index == "POLSTR1M" else day, today)
        if (level if equal else part) is None or rate != prev_rate:
            reprice(rate)
        weights = balance * _days(lo.day_count, prev, today) if i == 0 and today > prev else ZERO
        if i == 0 and scen.lump > ZERO:
            overpay(min(scen.lump, balance), rate)
        span = _days(lo.day_count, max(prev, today) if i == 0 else prev, day)
        interest = ((weights + balance * span) * rate / 100 / basis).quantize(
            money.CENT, ROUND_HALF_UP
        )
        # ACT365, łamany pierwszy okres: kapitał jak za pełny miesiąc, odsetki za faktyczne dni
        share = interest
        if i == 0 and basis == 365 and not _full_period(prev, day, lo.payment_day):
            share = (balance * rate / 100 / 12).quantize(money.CENT, ROUND_HALF_UP)
        if n_left <= 1:
            principal = balance
        elif equal:
            principal = min(balance, max((level or ZERO) - share, ZERO))
        else:
            principal = min(balance, part or ZERO)
        balance -= principal
        n_left -= 1
        extra = ZERO
        if scen.monthly > ZERO and balance > ZERO:
            extra = min(scen.monthly, balance)
            overpay(extra, rate)
        out.append(Installment(day, interest, principal, balance, extra, level))
        prev, prev_rate = day, rate
    return out


def schedule(loan: Loan) -> list[Installment]:
    """Harmonogram od dnia kapitału: raty po `principal_date` do `last_payment_date`."""
    return run(loan, loan.principal, loan.principal_date, loan.principal_date)


def summary(lo: Loan, rows: list[Installment], today: date) -> Summary:
    """Stan na `today`: kapitał po ostatniej racie do dziś, reszta z rat przed nami."""
    elapsed = [r for r in rows if r.day <= today]
    left = rows[len(elapsed) :]
    return Summary(
        principal=elapsed[-1].balance if elapsed else lo.principal,
        installment=left[0].payment if left else ZERO,
        count=len(left),
        payoff=rows[-1].day if rows else None,
        interest_left=sum((r.interest for r in left), ZERO),
    )


def reprices(conn: sqlite3.Connection, loan_id: int) -> list[Reprice]:
    """Przeliczenia kredytu w kolejności zapisu, także te cofnięte ręcznie."""
    rows = conn.execute("SELECT * FROM loan_reprice WHERE loan_id = ? ORDER BY rowid", (loan_id,))
    return [
        Reprice(
            reset=date.fromisoformat(r["reset_date"]),
            quote_day=date.fromisoformat(r["quote_date"]),
            old_principal=Decimal(r["old_principal"]),
            old_principal_date=date.fromisoformat(r["old_principal_date"]),
            old_rate=Decimal(r["old_reference_rate"]),
            old_installment=Decimal(r["old_installment"]) if r["old_installment"] else None,
            old_first_payment_date=(
                date.fromisoformat(r["old_first_payment_date"])
                if r["old_first_payment_date"]
                else None
            ),
            margin=Decimal(r["margin"]),
            installment_kind=r["installment_kind"],
            last_payment_date=date.fromisoformat(r["last_payment_date"]),
            payment_day=r["payment_day"],
            day_count=r["day_count"],
            round_installment=r["round_installment"],
            principal=Decimal(r["principal"]),
            rate=Decimal(r["reference_rate"]),
            paid=Installment(
                date.fromisoformat(r["reset_date"]),
                Decimal(r["paid_interest"]),
                Decimal(r["paid_principal"]),
                Decimal(r["principal"]),
            ),
        )
        for r in rows
    ]


def follows(
    trail: list[Reprice], origin: tuple[Decimal, date], state: tuple[Decimal, date]
) -> bool:
    """Czy stan (kapitał, dzień) wynika z `origin` i samych przeliczeń po nim. Dozwolony jest każdy
    stan z tego łańcucha, więc ręczne cofnięcie przeliczenia też."""
    allowed = {origin}
    for r in trail:
        if r.reset <= origin[1]:
            continue
        if (r.old_principal, r.old_principal_date) not in allowed:
            return False
        allowed.add((r.principal, r.reset))
    return state in allowed


def history(conn: sqlite3.Connection, lo: Loan) -> list[Installment]:
    """Raty sprzed automatycznych przeliczeń, których nie ma już w harmonogramie (do
    `principal_date` włącznie): z każdego śladu harmonogram z wartości sprzed, do dnia zmiany.
    Dzień z kilku śladów (po ręcznym cofnięciu) bierze się z nowszego."""
    found: dict[date, Installment] = {}
    for r in reprices(conn, lo.id):
        before = replace(
            lo,
            principal=r.old_principal,
            principal_date=r.old_principal_date,
            reference_rate=r.old_rate,
            installment=r.old_installment,
            first_payment_date=r.old_first_payment_date,
            margin=r.margin,
            installment_kind=r.installment_kind,
            last_payment_date=r.last_payment_date,
            payment_day=r.payment_day,
            day_count=r.day_count,
            round_installment=r.round_installment,
        )
        found.update((i.day, i) for i in schedule(before) if i.day < r.reset)
        found[r.reset] = r.paid
    return [found[day] for day in sorted(found) if day <= lo.principal_date]


def record_reprice(
    conn: sqlite3.Connection, lo: Loan, paid: Installment, quote_day: date, rate: Decimal
) -> None:
    """Korekta po racie `paid` z dnia zmiany: kapitał po niej, nowa stawka, rata liczona od nowa.
    Dwa zapisy — wołający otwiera transakcję."""
    first = lo.first_payment_date
    keep_first = first.isoformat() if first and first > paid.day else None
    conn.execute(
        "INSERT INTO loan_reprice (loan_id, reset_date, quote_date, old_principal,"
        " old_principal_date, old_reference_rate, old_installment, old_first_payment_date,"
        " margin, installment_kind, last_payment_date, payment_day, day_count, round_installment,"
        " principal, reference_rate, paid_interest, paid_principal, created_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            lo.id,
            paid.day.isoformat(),
            quote_day.isoformat(),
            str(lo.principal),
            lo.principal_date.isoformat(),
            str(lo.reference_rate),
            str(lo.installment) if lo.installment else None,
            first.isoformat() if first else None,
            str(lo.margin),
            lo.installment_kind,
            lo.last_payment_date.isoformat(),
            lo.payment_day,
            lo.day_count,
            lo.round_installment,
            str(paid.balance),
            str(trim_rate(rate)),
            str(paid.interest),
            str(paid.principal),
            now_iso(),
        ),
    )
    conn.execute(
        "UPDATE loan SET principal = ?, principal_date = ?, reference_rate = ?,"
        " installment = NULL, first_payment_date = ? WHERE id = ?",
        (str(paid.balance), paid.day.isoformat(), str(trim_rate(rate)), keep_first, lo.id),
    )


# Kwoty z harmonogramu dla serii rat: id serii → {pierwszy dzień miesiąca: rata}.
Plans = Mapping[int, Mapping[date, Decimal]]


def series_plans(conn: sqlite3.Connection) -> dict[int, dict[date, Decimal]]:
    """Harmonogramy aktywnych kredytów powiązanych z serią (M41 E3), z ratami sprzed
    automatycznych przeliczeń (M41 E3b)."""
    from budget import loan_bank  # import leniwy: loan_bank importuje ten moduł

    found = {
        lo.series_id: {
            r.day.replace(day=1): r.payment
            for r in history(conn, lo) + loan_bank.effective(conn, lo)
        }
        for lo in all_loans(conn)
        if lo.series_id is not None
    }
    return {**found, **loan_bank.plans(conn)}


def with_month_amount(s: Series, plans: Plans, month: date) -> Series:
    """Seria z kwotą oczekiwaną miesiąca `month` z harmonogramu kredytu: przed pierwszym wierszem
    (po korekcie kapitału) jego rata, po ostatnim i bez kredytu — kwota serii."""
    plan = plans.get(s.id)
    if not plan:
        return s
    amount = plan.get(month)
    if amount is None and month < min(plan):
        amount = plan[min(plan)]
    return s if amount is None else replace(s, expected_amount=amount)


@dataclass(frozen=True)
class Drift:
    day: date  # dzień raty z księgi
    paid: Decimal
    expected: Decimal  # rata z harmonogramu najbliższa temu dniowi


def drift(rows: list[Installment], paid_day: date, paid: Decimal) -> Drift | None:
    """Rata z księgi vs harmonogram: różnica powyżej `DRIFT` zwykle znaczy zmianę stopy (WIBOR)."""
    near = min(rows, key=lambda r: abs((r.day - paid_day).days), default=None)
    if near is None or abs((near.day - paid_day).days) > DRIFT_DAYS or near.payment == ZERO:
        return None
    if abs(paid - near.payment) / near.payment <= DRIFT:
        return None
    return Drift(paid_day, paid, near.payment)


def set_series(conn: sqlite3.Connection, loan_id: int, series_id: int | None) -> None:
    """Seria rat w księdze (tylko wydatkowa, nie z innego aktywnego kredytu); `None` odpina."""
    get(conn, loan_id)
    if series_id is not None and S.get(conn, series_id).direction != "out":
        raise LoanError("Rata kredytu to seria wydatkowa.")
    other = next(
        (lo for lo in all_loans(conn) if lo.id != loan_id and lo.series_id == series_id), None
    )
    if series_id is not None and other:
        raise LoanError(f"Ta seria jest już powiązana z kredytem „{other.name}”.")
    conn.execute("UPDATE loan SET series_id = ? WHERE id = ?", (series_id, loan_id))
