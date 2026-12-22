"""M43: harmonogram spłaty z PDF-u banku (tekst syntetyczny, bez danych klienta)."""

from __future__ import annotations

import sqlite3
from collections.abc import AsyncIterator
from datetime import date
from decimal import Decimal

import httpx
import pytest

from budget import loan, loan_bank, wibor
from budget.service import Service

from .test_categorize_engine import conn
from .test_loan import _series, make
from .test_web import _client

__all__ = ["conn", "service"]
from .test_web import service

TEXT = """Dane kredytu
Nr rachunku/NRB:
00 0000 0000 0000 0000 0000 0000
Data zawarcia umowy:
02.12.2026
Oprocentowanie:
5,0000%
Kwota udzielonego kredytu:
12\xa0000,00PLN
Data płatności Nazwa transakcji Suma
15.01.2027 Płatność 4\xa0100,00\xa0PLN 4\xa0000,00\xa0PLN 100,00\xa0PLN 8\xa0000,00\xa0PLN
15.01.2027 Ub. Ochronne 10,00\xa0
15.02.2027 Płatność 4\xa0060,00\xa0PLN 4\xa0000,00\xa0PLN 60,00\xa0PLN 4\xa0000,00\xa0PLN
15.02.2027 Ub. Ochronne 7,00\xa0
15.03.2027 Płatność 4\xa0020,00\xa0PLN 4\xa0000,00\xa0PLN 20,00\xa0PLN 0,00\xa0PLN
15.03.2027 Ub. Ochronne 4,00\xa0
Harmonogram spłaty kredytu
Data: 22.12.2026
"""


def D(v: str) -> Decimal:
    return Decimal(v)


def test_parse_reads_rows_and_insurance() -> None:
    bank = loan_bank.parse(TEXT)
    assert (bank.doc_date, bank.signed, bank.issued, bank.rate) == (
        date(2026, 12, 22),
        date(2026, 12, 2),
        D("12000.00"),
        D("5.0000"),
    )
    assert [r.payment for r in bank.rows] == [D("4100.00"), D("4060.00"), D("4020.00")]
    assert [r.insurance for r in bank.rows] == [D("10.00"), D("7.00"), D("4.00")]
    assert bank.rows[-1].balance == 0


@pytest.mark.parametrize(
    ("old", "new", "message"),
    [
        (
            "4\xa0060,00\xa0PLN 4\xa0000,00\xa0PLN 60,00",
            "4\xa0061,00\xa0PLN 4\xa0000,00\xa0PLN 60,00",
            "Wiersz 2: rata",
        ),
        (
            "4\xa0000,00\xa0PLN 60,00\xa0PLN 4\xa0000,00",
            "3\xa0999,00\xa0PLN 61,00\xa0PLN 4\xa0000,00",
            "Wiersz 2",
        ),
        (
            "4\xa0020,00\xa0PLN 4\xa0000,00\xa0PLN 20,00\xa0PLN 0,00",
            "4\xa0020,00\xa0PLN 3\xa0000,00\xa0PLN 1\xa0020,00\xa0PLN 0,00",
            "Wiersz 3",
        ),
        ("Kwota udzielonego kredytu", "Kwota", "Kwota udzielonego kredytu"),
        ("Płatność", "Rata", "żadnych rat"),
    ],
)
def test_parse_rejects_inconsistent_text(old: str, new: str, message: str) -> None:
    text = TEXT.replace(old, new)
    assert text != TEXT
    with pytest.raises(loan.LoanError, match=message):
        loan_bank.parse(text)


def test_parse_rejects_truncated_schedule() -> None:
    cut = "\n".join(line for line in TEXT.splitlines() if "15.03.2027" not in line)
    with pytest.raises(loan.LoanError, match="niepełny"):
        loan_bank.parse(cut)


def _imported(conn: sqlite3.Connection, today: date = date(2026, 12, 22)) -> tuple[int, int, int]:
    lid = make(
        conn,
        principal="12000",
        principal_date="2026-12-02",
        reference_rate="3",
        margin="2",
        last_payment_date="2027-03-15",
        payment_day="15",
    )
    rate, ins = _series(conn), _series(conn)
    loan.set_series(conn, lid, rate)
    loan_bank.apply(conn, lid, loan_bank.parse(TEXT), ins, today)
    return lid, rate, ins


def test_apply_corrects_loan_and_feeds_series_plans(conn: sqlite3.Connection) -> None:
    lid, rate, ins = _imported(conn)
    lo = loan.get(conn, lid)
    assert (lo.principal, lo.principal_date) == (D("12000.00"), date(2026, 12, 2))
    assert lo.installment == D("4060.00")  # najczęstsza rata bez łamanej ostatniej
    assert lo.first_payment_date == date(2027, 1, 15)
    plans = loan.series_plans(conn)
    assert plans[rate][date(2027, 1, 1)] == D("4100.00")
    assert plans[rate][date(2027, 3, 1)] == D("4020.00")
    assert plans[ins] == {
        date(2027, 1, 1): D("10.00"),
        date(2027, 2, 1): D("7.00"),
        date(2027, 3, 1): D("4.00"),
    }


def test_effective_uses_bank_rows_until_rate_changes(conn: sqlite3.Connection) -> None:
    lid, _, ins = _imported(conn)
    lo = loan.get(conn, lid)
    assert [i.payment for i in loan_bank.effective(conn, lo)] == [
        D("4100.00"),
        D("4060.00"),
        D("4020.00"),
    ]
    loan.save(
        conn,
        loan_id=lid,
        name=lo.name,
        principal="12000",
        principal_date="2026-12-02",
        reference_rate="4",
        margin="2",
        installment_kind="equal",
        last_payment_date="2027-03-15",
        payment_day="15",
        first_payment_date="2027-01-15",
    )
    lo = loan.get(conn, lid)
    assert loan_bank.current(conn, lo) is None  # stopa inna niż w PDF-ie
    assert loan_bank.effective(conn, lo) == loan.schedule(lo)
    assert ins not in loan.series_plans(conn)


def test_apply_after_first_payment_starts_from_paid_row(conn: sqlite3.Connection) -> None:
    lid, _, _ = _imported(conn, today=date(2027, 2, 20))
    lo = loan.get(conn, lid)
    assert (lo.principal, lo.principal_date) == (D("4000.00"), date(2027, 2, 15))
    assert [i.day for i in loan_bank.effective(conn, lo)] == [date(2027, 3, 15)]


@pytest.fixture(autouse=True)
def _offline(monkeypatch: pytest.MonkeyPatch) -> None:
    async def refresh(*args: object) -> None:
        return None

    monkeypatch.setattr(wibor, "refresh", refresh)


@pytest.fixture
async def client(service: Service) -> AsyncIterator[httpx.AsyncClient]:
    async with _client(service) as c:
        yield c


async def test_upload_preview_confirm(
    client: httpx.AsyncClient, service: Service, monkeypatch: pytest.MonkeyPatch
) -> None:
    lid = make(
        service.conn,
        principal="12000",
        principal_date="2026-12-02",
        last_payment_date="2027-03-15",
        payment_day="15",
    )
    monkeypatch.setattr(loan_bank, "pdf_text", lambda data: TEXT)
    files = {"file": ("h.pdf", b"%PDF-fake", "application/pdf")}
    resp = await client.post(f"/loan/{lid}/bank-schedule", files=files)
    assert resp.status_code == 303
    page = (await client.get("/loan")).text
    assert "Harmonogram z banku z 22.12.2026" in page and "Zatwierdź harmonogram" in page
    assert loan_bank.saved(service.conn, lid) is None  # przed zatwierdzeniem nic nie zapisane
    assert (await client.post(f"/loan/{lid}/bank-schedule/confirm", data={})).status_code == 303
    assert loan_bank.saved(service.conn, lid) is not None
    assert loan_bank.staged(service.conn, lid) is None
    assert "obowiązuje" in (await client.get("/loan")).text


async def test_upload_rejects_garbage_and_big_files(
    client: httpx.AsyncClient, service: Service
) -> None:
    lid = make(service.conn)
    bad = await client.post(f"/loan/{lid}/bank-schedule", files={"file": ("x.pdf", b"nie pdf")})
    assert bad.status_code == 303 and loan_bank.staged(service.conn, lid) is None
    big = b"0" * (5 * 1024 * 1024 + 1)
    resp = await client.post(f"/loan/{lid}/bank-schedule", files={"file": ("x.pdf", big)})
    assert resp.status_code == 303 and loan_bank.staged(service.conn, lid) is None


def test_changes_ignore_shifted_first_day_and_sum_same_day_insurance() -> None:
    shifted = TEXT.replace("15.01.2027", "16.01.2027").replace(
        "15.03.2027 Ub. Ochronne 4,00\xa0",
        "15.03.2027 Ub. Ochronne 4,00\xa0\n15.03.2027 Ub. Ochronne 1,50\xa0",
    )
    bank = loan_bank.parse(shifted)
    assert bank.rows[-1].insurance == D("5.50")
    lo = loan.Loan(
        1, "Dom", D("12000"), date(2026, 12, 2), D("3"), D("2"), "equal", date(2027, 3, 15), 15
    )
    c = loan_bank.changes(lo, bank, date(2026, 12, 22))
    assert (c.payment_day, c.first_payment_date) == (15, None)
