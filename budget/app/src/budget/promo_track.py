"""Śledzenie promocji bankowych (M22 E5, dawne M17): okres, warunki, postęp, premia do odebrania.

Postęp z księgi tylko dla śledzeń z `ledger`: banku z „millen” w nazwie albo ręcznie wpisanej
edycji (M32 E2). Liczy się liczba zakupów kartą (`payments`) i suma wpływów (`income`) w okresie
całej promocji oraz liczba transakcji bezgotówkowych w bieżącym miesiącu (`cashless`: karta i BLIK
na kontach tego banku, bez przelewów własnych). M41: wpływ w bieżącym miesiącu (`income_month`:
liczy przelewy własne z innego banku, nie z tego samego) i nagroda (`reward`: wpływ dokładnie tej
kwoty od startu). Pozostałe warunki (`balance`, `manual`) odhacza użytkownik. Wypłacona premia
trafia do `invest_asset` albo tylko do wpływów. M41: „kroki z terminem” (`step`) to śledzenie bez
licznika i premii — same warunki ręczne i data, zamykane statusem `done`.
"""

from __future__ import annotations

import calendar
import sqlite3
from collections.abc import Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any

from budget import card, ledger, money
from budget.invest import InvestError, save_asset
from budget.kinds import PURCHASE_KINDS, Kind
from budget.piggy import PiggyError, parse_amount
from budget.settings import Settings
from budget.spending import month_start
from budget.storage.db import now_iso
from budget.suggest import client
from budget.suggest import engine as suggest
from budget.suggest.client import AIError

KIND_LABELS = {
    "payments": "liczba płatności kartą",
    "cashless": "transakcje bezgotówkowe w miesiącu (karta, BLIK)",
    "income": "suma wpływów (zł)",
    "income_month": "wpływ w miesiącu (zł)",
    "reward": "nagroda (wpływ dokładnie tej kwoty)",
    "balance": "saldo na dzień (ręcznie)",
    "manual": "inny krok (ręcznie)",
    "step": "krok z terminem (ręcznie)",
}
KINDS = tuple(KIND_LABELS)
AI_KINDS = tuple(k for k in KINDS if k not in ("income_month", "reward", "step"))
TARGET_KINDS = ("payments", "income", "cashless", "income_month", "reward")  # próg i licznik
# wymóg wpływu co miesiąc nie łączy się w jednym śledzeniu z licznikami ani nagrodą
INCOME_MONTH_CLASH = frozenset(TARGET_KINDS) - {"income_month"}
EDITION_LABELS = {
    "cashless": "Transakcje bezgotówkowe w miesiącu (karta, BLIK)",
    "income_month": "Wpływ na konto w każdym miesiącu",
    "reward": "Nagroda od banku (wpływ dokładnie tej kwoty)",
    "steps": "Kroki z terminem (bez licznika)",
}
INCOME_REMIND_DAY = 25  # od tego dnia miesiąca alarm o brakującym wpływie
INCOME_END_DAYS = 30  # dzwonek: tyle dni przed końcem okresu wymaganych wpływów
LEDGER_BANK = "millen"
REMIND_DAYS = 7  # dzwonek: tyle dni przed końcem, gdy warunki niespełnione
INCOME_KINDS = (Kind.TRANSFER_IN.value, Kind.OTHER.value)
CASHLESS_KINDS = tuple(k.value for k in sorted(PURCHASE_KINDS))
CASHLESS_REMIND_DAYS = (14, 7, 2)  # push przed końcem edycji z niespełnionym licznikiem
STEPS_REMIND_DAYS = (14, 7, 2)  # push przed terminem kroków (M41)
STEPS_WARN_DAYS = 14  # dzwonek: od tylu dni przed terminem kroków ostrzeżenie
USAGE_KEY = "invest_usage"
SCHEMA_NAME = "warunki_promocji"
SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "bonus": {"type": "number"},
        "conditions": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "kind": {"type": "string", "enum": list(AI_KINDS)},
                    "label": {"type": "string"},
                    "target": {"type": "number"},
                },
                "required": ["kind", "label", "target"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["bonus", "conditions"],
    "additionalProperties": False,
}


class PromoError(InvestError):
    pass


def blocked_kinds(kinds: AbstractSet[str]) -> frozenset[str]:
    """Rodzaje warunków, których nie można dodać do śledzenia z warunkami `kinds`."""
    if "income_month" in kinds:
        return INCOME_MONTH_CLASH
    return frozenset() if kinds.isdisjoint(INCOME_MONTH_CLASH) else frozenset({"income_month"})


@dataclass(frozen=True)
class Proposal:
    bonus: Decimal | None
    conditions: tuple[tuple[str, str, Decimal | None], ...]  # (rodzaj, opis, próg)


@dataclass(frozen=True)
class Condition:
    id: int
    kind: str
    label: str
    target: Decimal | None
    done: bool
    proposed: bool
    progress: Decimal | None  # z księgi; None = odhaczane ręcznie

    @property
    def met(self) -> bool:
        if self.progress is not None and self.target is not None:
            return self.progress >= self.target
        return self.done

    @property
    def missing(self) -> int:
        """Ile jeszcze do progu (tylko warunki liczone z księgi)."""
        if self.progress is None or self.target is None:
            return 0
        return max(int(self.target - self.progress), 0)


@dataclass(frozen=True)
class Track:
    id: int
    offer_id: int | None
    bank: str
    title: str
    start: date
    end: date
    bonus: Decimal | None
    status: str
    conditions: tuple[Condition, ...]

    @property
    def met(self) -> bool:
        if self.monthly_income:  # warunek na cały okres: nie ma czego „odbierać”
            return False
        return bool(self.conditions) and all(c.met for c in self.conditions)

    @property
    def steps(self) -> bool:
        """„Kroki z terminem” (M41): są kroki i żadnego licznika."""
        kinds = {c.kind for c in self.conditions}
        return "step" in kinds and kinds.isdisjoint(TARGET_KINDS)

    @property
    def blocked_kinds(self) -> frozenset[str]:
        return blocked_kinds({c.kind for c in self.conditions})

    @property
    def monthly_income(self) -> Condition | None:
        return next((c for c in self.conditions if c.kind == "income_month"), None)

    @property
    def reward_missing(self) -> bool:
        return any(c.kind == "reward" and not c.met for c in self.conditions)

    def income_missing(self, today: date) -> bool:
        """Od 25. dnia miesiąca w okresie śledzenia, gdy wymaganego wpływu jeszcze nie ma."""
        c = self.monthly_income
        return (
            c is not None
            and not c.met
            and today.day >= INCOME_REMIND_DAY
            and self.start <= today <= self.end
        )

    @property
    def cashless(self) -> Condition | None:
        """Licznik transakcji bezgotówkowych (M32), jeśli śledzenie liczy go z księgi."""
        return next(
            (c for c in self.conditions if c.kind == "cashless" and c.progress is not None), None
        )

    def days_left(self, today: date) -> int:
        return (self.end - today).days

    def remind(self, today: date) -> bool:
        """Dzwonek: warunki spełnione (odbierz premię) albo koniec blisko lub minął (zamknij)."""
        return self.status == "active" and (self.met or self.days_left(today) <= REMIND_DAYS)


def _plus_months(day: date, months: int) -> date:
    """Ta sama data za `months` miesięcy (31 stycznia + 1 = ostatni dzień lutego)."""
    index = day.year * 12 + day.month - 1 + months
    year, month = divmod(index, 12)
    return date(year, month + 1, min(day.day, calendar.monthrange(year, month + 1)[1]))


def count_cashless(conn: sqlite3.Connection, bank: str, start: date, end: date) -> int:
    """Karta i BLIK (zakupy, bez zwrotów i przelewów własnych) na kontach banku w `start`..`end`."""
    placeholders = ", ".join("?" * len(CASHLESS_KINDS))
    return int(
        conn.execute(
            "SELECT count(*) FROM txn t JOIN account a ON a.id = t.account_id "
            f"WHERE a.bank = ? COLLATE NOCASE AND t.kind IN ({placeholders}) "
            "AND t.status = 'BOOK' AND t.amount LIKE '-%' AND t.transfer_group IS NULL "
            "AND t.booking_date BETWEEN ? AND ?",
            (bank, *CASHLESS_KINDS, start.isoformat(), end.isoformat()),
        ).fetchone()[0]
    )


def _ledger_bank(bank: str | None) -> str | None:
    """Nazwa do dopasowania kont księgi: Millennium po `LEDGER_BANK`, inny bank po swojej."""
    if not bank:
        return None
    return LEDGER_BANK if LEDGER_BANK in bank.lower() else bank


# konto `a` należy do banku śledzenia (parametry: bank, bank); Millennium po fragmencie nazwy
BANK_WHERE = (
    "(a.bank = ? COLLATE NOCASE OR "
    f"(? = '{LEDGER_BANK}' AND instr(lower(a.bank), '{LEDGER_BANK}') > 0))"
)


def _credits(
    conn: sqlite3.Connection, bank: str | None, start: date, end: date
) -> list[sqlite3.Row]:
    """Wpływy na konta `current` banku zaksięgowane w `start`..`end`."""
    placeholders = ", ".join("?" * len(INCOME_KINDS))
    return conn.execute(
        "SELECT t.* FROM txn t JOIN account a ON a.id = t.account_id "
        f"WHERE a.kind = 'current' AND {BANK_WHERE} AND t.kind IN ({placeholders}) "
        "AND t.status = 'BOOK' AND t.amount NOT LIKE '-%' AND t.booking_date BETWEEN ? AND ?",
        (bank, bank, *INCOME_KINDS, start.isoformat(), end.isoformat()),
    ).fetchall()


def _within_bank(
    conn: sqlite3.Connection, bank: str | None, rows: list[sqlite3.Row], savings: AbstractSet[int]
) -> set[int]:
    """Wpływy będące przerzuceniem własnych pieniędzy w obrębie tego samego banku."""
    numbers = {
        ledger._nrb(r["iban"])
        for r in conn.execute(f"SELECT a.iban FROM account a WHERE {BANK_WHERE}", (bank, bank))
        if r["iban"]
    }
    codes = {n[2:6] for n in numbers}  # numer rozliczeniowy banku w NRB
    numbers |= {
        r[0]
        for r in conn.execute("SELECT account_number FROM savings_account")
        if r[0][2:6] in codes
    }
    out = set()
    for t in rows:
        paired = t["transfer_group"] is not None or int(t["id"]) in savings
        # druga strona: ta sama grupa albo para konto ↔ oszczędności
        pair = (
            paired
            and conn.execute(
                "SELECT 1 FROM txn o JOIN account a ON a.id = o.account_id "
                f"WHERE {BANK_WHERE} AND o.account_id != ? AND o.status = 'BOOK' "
                "AND (o.transfer_group = ? OR (? AND o.amount = '-' || ? "
                "AND abs(julianday(o.booking_date) - julianday(?)) <= ?))",
                (
                    bank,
                    bank,
                    t["account_id"],
                    t["transfer_group"],
                    int(t["id"]) in savings,
                    t["amount"],
                    t["booking_date"],
                    ledger.TRANSFER_WINDOW.days,
                ),
            ).fetchone()
        )
        if pair or ledger._nrb(t["counterparty_account"]) in numbers:
            out.add(int(t["id"]))
    return out


def _progress(
    conn: sqlite3.Connection,
    r: sqlite3.Row,
    t: sqlite3.Row,
    today: date,
    savings: AbstractSet[int],  # przelew z własnych oszczędności to nie wpływ
) -> Decimal | None:
    if not t["ledger"] or r["kind"] not in TARGET_KINDS:
        return None
    start, end = date.fromisoformat(t["start_date"]), date.fromisoformat(t["end_date"])
    # liczniki miesięczne: bieżący miesiąc przycięty do okresu edycji
    lo, hi = max(month_start(today), start), min(card.last_day(today), end)
    if r["kind"] == "cashless":
        return Decimal(count_cashless(conn, t["bank"], lo, hi))
    bank = _ledger_bank(t["bank"])
    if r["kind"] == "income_month":
        rows = _credits(conn, bank, lo, hi)
        own = _within_bank(conn, bank, rows, savings)
        return money.total(row["amount"] for row in rows if int(row["id"]) not in own)
    if r["kind"] == "reward":  # bank nie płaci nagrody przelewem własnym
        target = Decimal(r["target"])
        found = any(
            Decimal(row["amount"]) == target
            and row["transfer_group"] is None
            and int(row["id"]) not in savings
            for row in _credits(conn, bank, start, date.max)
        )
        return target if found else Decimal(0)
    if r["kind"] == "payments":
        return Decimal(card.count_purchases(conn, start, end, _ledger_bank(t["bank"])))
    placeholders = ", ".join("?" * len(INCOME_KINDS))
    return money.total(
        row["amount"]
        for row in conn.execute(
            "SELECT t.id, t.amount FROM txn t JOIN account a ON a.id = t.account_id "
            f"WHERE a.kind = 'current' AND t.kind IN ({placeholders}) AND t.status = 'BOOK' "
            "AND t.amount NOT LIKE '-%' AND t.transfer_group IS NULL "
            "AND t.booking_date BETWEEN ? AND ?",
            (*INCOME_KINDS, start.isoformat(), end.isoformat()),
        )
        if int(row["id"]) not in savings
    )


def _target(kind: str, value: str | None) -> Decimal | None:
    """Próg warunku; licznik transakcji bez groszy („0/5”, nie „0/5.00”)."""
    if value is None:
        return None
    target = Decimal(value)
    if kind in ("cashless", "payments") and target == target.to_integral_value():
        return target.to_integral_value()
    return target


def _track(
    conn: sqlite3.Connection, t: sqlite3.Row, today: date, savings: AbstractSet[int]
) -> Track:
    conds = tuple(
        Condition(
            r["id"],
            r["kind"],
            r["label"],
            _target(r["kind"], r["target"]),
            bool(r["done"]),
            bool(r["proposed"]),
            _progress(conn, r, t, today, savings),
        )
        for r in conn.execute(
            "SELECT * FROM promo_condition WHERE track_id = ? ORDER BY id", (t["id"],)
        )
    )
    return Track(
        t["id"],
        t["offer_id"],
        t["bank"],
        t["title"],
        date.fromisoformat(t["start_date"]),
        date.fromisoformat(t["end_date"]),
        Decimal(t["bonus"]) if t["bonus"] else None,
        t["status"],
        conds,
    )


def tracks(
    conn: sqlite3.Connection,
    *,
    status: str | None = None,
    today: date | None = None,
    savings_ids: AbstractSet[int] | None = None,
) -> list[Track]:
    """Śledzenia od najbliższego końca; `status` None = wszystkie.

    `today` wyznacza miesiąc liczników miesięcznych (domyślnie dzień systemowy).
    `savings_ids` to gotowe `ledger.savings_transfer_ids` (np. z `Snapshot`); None = policz."""
    today = today or date.today()
    where, args = ("WHERE status = ?", (status,)) if status else ("", ())
    if savings_ids is None:  # raz na wywołanie, nie na każdy warunek
        savings_ids = ledger.savings_transfer_ids(conn)
    return [
        _track(conn, t, today, savings_ids)
        for t in conn.execute(
            f"SELECT * FROM promo_track {where} ORDER BY end_date, id", args
        ).fetchall()
    ]


def active_for_bank(
    conn: sqlite3.Connection,
    bank_like: str,
    today: date,
    savings_ids: AbstractSet[int] | None = None,
) -> Track | None:
    """Aktywna edycja banku, którego nazwa zawiera `bank_like` (bez wielkości liter), z `today`
    w okresie; przy kilku ta o najpóźniejszym końcu. `savings_ids` jak w `tracks`.
    Śledzenia wpływu, nagrody i kroków (M41) to nie promocja oszczędności — pomijane."""
    row = conn.execute(
        "SELECT * FROM promo_track WHERE status = 'active' AND instr(lower(bank), lower(?)) > 0 "
        "AND start_date <= ? AND end_date >= ? AND NOT EXISTS (SELECT 1 FROM promo_condition c "
        "WHERE c.track_id = promo_track.id AND c.kind IN ('income_month', 'reward', 'step')) "
        "ORDER BY end_date DESC, id DESC LIMIT 1",
        (bank_like, today.isoformat(), today.isoformat()),
    ).fetchone()
    if row is None:
        return None
    return _track(
        conn,
        row,
        today,
        ledger.savings_transfer_ids(conn) if savings_ids is None else savings_ids,
    )


def start(conn: sqlite3.Connection, offer_id: int, today: date) -> int:
    """„Skorzystaj”: śledzenie z oferty (okres = długość promocji, domyślnie 3 mies.)."""
    o = conn.execute(
        "SELECT * FROM invest_offer WHERE id = ? AND archived_at IS NULL AND status = 'confirmed'",
        (offer_id,),
    ).fetchone()
    if o is None:
        raise PromoError("Nie ma takiej oferty.")
    if conn.execute(
        "SELECT 1 FROM promo_track WHERE offer_id = ? AND status = 'active'", (offer_id,)
    ).fetchone():
        raise PromoError("Ta oferta jest już śledzona.")
    length = o["months"] or 3
    end = _plus_months(today, length)
    cur = conn.execute(
        "INSERT INTO promo_track (offer_id, bank, title, start_date, end_date, ledger, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            offer_id,
            o["bank"],
            f"{o['bank']} — {o['kind']}",
            today.isoformat(),
            end.isoformat(),
            int(LEDGER_BANK in o["bank"].lower()),
            now_iso(),
        ),
    )
    return int(cur.lastrowid or 0)


def start_edition(
    conn: sqlite3.Connection,
    bank: str,
    title: str,
    start_day: date,
    end_day: date,
    threshold: int | str,
    kind: str = "cashless",
    steps: str = "",
) -> int:
    """Edycja promocji wpisana ręcznie (M32 E2): okres, próg i licznik z księgi (`kind`).
    Rodzaj `steps` (M41) nie ma progu ani licznika: każdy wiersz `steps` to krok do odhaczenia.

    Parametry edycji to stan wpisany przez użytkownika; parser regulaminu (E3) ich nie ustawia."""
    clean_bank, clean_title = " ".join(bank.split())[:40], " ".join(title.split())[:80]
    if not clean_bank:
        raise PromoError("Podaj bank.")
    banks = {b.casefold(): b for b in known_banks(conn)}
    if clean_bank.casefold() not in banks:
        raise PromoError(f"Nieznany bank: {clean_bank}. Wybierz z listy banków w księdze.")
    clean_bank = banks[clean_bank.casefold()]
    if end_day < start_day:
        raise PromoError("Koniec promocji nie może być przed jej początkiem.")
    if kind not in EDITION_LABELS:
        raise PromoError("Wybierz rodzaj licznika.")
    raw = str(threshold).strip()
    labels = [line for line in steps.splitlines() if line.strip()]
    if kind == "steps":
        if not labels:
            raise PromoError("Wpisz co najmniej jeden krok.")
    elif kind == "cashless":
        if not (raw.isdecimal() and 1 <= int(raw) <= 100):
            raise PromoError("Próg transakcji: od 1 do 100.")
    else:
        amount = parse_amount(raw, "kwotę")
        if amount is None:
            raise PromoError("Podaj kwotę.")
        raw = str(amount)
    cur = conn.execute(
        "INSERT INTO promo_track (bank, title, start_date, end_date, ledger, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (
            clean_bank,
            clean_title or f"{clean_bank} — promocja",
            start_day.isoformat(),
            end_day.isoformat(),
            int(kind != "steps"),
            now_iso(),
        ),
    )
    track_id = int(cur.lastrowid or 0)
    if kind == "steps":
        for label in labels:
            add_condition(conn, track_id, "step", label)
        return track_id
    add_condition(conn, track_id, kind, EDITION_LABELS[kind], raw)
    if kind == "reward":
        set_bonus(conn, track_id, raw)
    return track_id


def known_banks(conn: sqlite3.Connection) -> list[str]:
    """Banki kont w księdze — podpowiedź dla formularza edycji."""
    return [
        r[0]
        for r in conn.execute(
            "SELECT DISTINCT bank FROM account WHERE bank IS NOT NULL AND bank != '' ORDER BY bank"
        )
    ]


def _track_row(conn: sqlite3.Connection, track_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM promo_track WHERE id = ?", (track_id,)).fetchone()
    if row is None:
        raise PromoError("Nie ma takiego śledzenia.")
    return row  # type: ignore[no-any-return]


def set_bonus(conn: sqlite3.Connection, track_id: int, bonus: str | None) -> None:
    _track_row(conn, track_id)
    value = parse_amount(bonus, "premię")
    conn.execute(
        "UPDATE promo_track SET bonus = ? WHERE id = ?",
        (None if value is None else str(value), track_id),
    )


def add_condition(
    conn: sqlite3.Connection,
    track_id: int,
    kind: str,
    label: str,
    target: str | None = None,
    *,
    proposed: bool = False,
) -> int:
    _track_row(conn, track_id)
    clean = " ".join(label.split())[:120]
    if kind not in KINDS:
        raise PromoError("Wybierz rodzaj warunku.")
    if not clean:
        raise PromoError("Opisz warunek.")
    existing = {
        r[0]
        for r in conn.execute("SELECT kind FROM promo_condition WHERE track_id = ?", (track_id,))
    }
    if kind in blocked_kinds(existing):
        raise PromoError("Wymóg wpływu co miesiąc i liczniki śledź osobno.")
    value = parse_amount(target, "wartość warunku")
    if kind in TARGET_KINDS and value is None:
        raise PromoError("Podaj próg warunku, np. 5 płatności albo 1000 zł.")
    cur = conn.execute(
        "INSERT INTO promo_condition (track_id, kind, label, target, proposed) "
        "VALUES (?, ?, ?, ?, ?)",
        (track_id, kind, clean, None if value is None else str(value), int(proposed)),
    )
    return int(cur.lastrowid or 0)


def toggle_condition(conn: sqlite3.Connection, condition_id: int) -> None:
    """Odhaczenie ręczne; zatwierdza też propozycję LLM."""
    cur = conn.execute(
        "UPDATE promo_condition SET done = 1 - done, proposed = 0 WHERE id = ?", (condition_id,)
    )
    if not cur.rowcount:
        raise PromoError("Nie ma takiego warunku.")


def confirm_condition(conn: sqlite3.Connection, condition_id: int) -> None:
    """Zatwierdzenie propozycji LLM bez zmiany odhaczenia."""
    cur = conn.execute("UPDATE promo_condition SET proposed = 0 WHERE id = ?", (condition_id,))
    if not cur.rowcount:
        raise PromoError("Nie ma takiego warunku.")


def delete_condition(conn: sqlite3.Connection, condition_id: int) -> None:
    conn.execute("DELETE FROM promo_condition WHERE id = ?", (condition_id,))


def set_status(conn: sqlite3.Connection, track_id: int, status: str) -> None:
    if status not in ("failed", "cancelled", "active", "done"):
        raise PromoError("Nieznany status.")
    if _track_row(conn, track_id)["status"] == "paid":
        raise PromoError("Premia jest już odebrana.")
    if (
        status == "done"
        and not conn.execute(
            "SELECT 1 FROM promo_condition WHERE track_id = ? AND kind IN ('step', 'income_month')",
            (track_id,),
        ).fetchone()
    ):
        raise PromoError("Zamknąć można tylko śledzenie z krokami albo z wymogiem wpływu.")
    conn.execute("UPDATE promo_track SET status = ? WHERE id = ?", (status, track_id))


def mark_paid(conn: sqlite3.Connection, track_id: int, paid_to: str, today: date) -> None:
    """Premia wypłacona: do aktywów (`asset`) albo tylko do wpływów (`income`)."""
    t = _track_row(conn, track_id)
    if t["status"] != "active":
        raise PromoError("Ta promocja jest już zamknięta.")
    if paid_to not in ("asset", "income"):
        raise PromoError("Wybierz, gdzie trafiła premia.")
    if paid_to == "asset":
        if not t["bonus"]:
            raise PromoError("Najpierw wpisz kwotę premii.")
        save_asset(
            conn,
            asset_id=None,
            kind="account",
            name=f"Premia: {t['title']}"[:60],
            amount=t["bonus"],
            rate=None,
            start=None,
            maturity=None,
            ike=False,
        )
    conn.execute(
        "UPDATE promo_track SET status = 'paid', paid_at = ?, paid_to = ? WHERE id = ?",
        (today.isoformat(), paid_to, track_id),
    )


def register(items: Sequence[Track]) -> tuple[Decimal, Decimal]:
    """Rejestr premii: (należne = aktywne ze spełnionymi warunkami, wypłacone)."""
    due = money.total(t.bonus for t in items if t.status == "active" and t.met and t.bonus)
    paid = money.total(t.bonus for t in items if t.status == "paid" and t.bonus)
    return due, paid


# --- propozycja warunków i premii od modelu ---------------------------------------------------


def build_prompt(text: str) -> str:
    return (
        "Z opisu promocji bankowej wyciągnij premię w złotych i warunki jej otrzymania. "
        "Niczego nie zgaduj: gdy opis nie podaje premii, bonus = 0, a gdy nie podaje warunków, "
        "zwróć pustą listę. Pola warunku: kind (payments = liczba płatności kartą, income = "
        "suma wpływów na konto w zł, balance = saldo utrzymane na dany dzień, manual = inny krok, "
        "np. aktywacja aplikacji), label (opis jednym zdaniem po polsku), target (liczba "
        "płatności albo kwota w zł; 0 dla balance i manual).\n\n"
        f"Opis promocji: {text}"
    )


def parse_proposal(result: dict[str, Any]) -> Proposal:
    """Odpowiedź modelu → tylko pozycje, które przechodzą walidację (resztę odrzucamy po cichu)."""
    bonus: Decimal | None
    try:
        bonus = Decimal(str(result.get("bonus")))
    except InvalidOperation:
        bonus = None
    if bonus is None or not bonus.is_finite() or not 0 < bonus < 100_000:
        bonus = None
    out = []
    for raw in result.get("conditions") or []:
        if not isinstance(raw, dict) or raw.get("kind") not in AI_KINDS:
            continue
        label = " ".join(str(raw.get("label", "")).split())[:120]
        try:
            target: Decimal | None = Decimal(str(raw.get("target")))
        except InvalidOperation:
            target = None
        if target is not None and not (target.is_finite() and 0 < target < 1_000_000):
            target = None
        if not label or (raw["kind"] in ("payments", "income") and target is None):
            continue
        out.append((raw["kind"], label, target))
    return Proposal(bonus, tuple(out))


async def propose(
    conn: sqlite3.Connection,
    settings: Settings,
    today: date,
    track_id: int,
    call: suggest.Call = client.complete,
) -> str | None:
    """Wstępne warunki i premia z tekstu oferty (jako propozycje do sprawdzenia).

    Zwraca komunikat dla użytkownika, gdy się nie udało; śledzenie zostaje bez warunków."""
    t = _track_row(conn, track_id)
    offer = conn.execute("SELECT * FROM invest_offer WHERE id = ?", (t["offer_id"],)).fetchone()
    text = (offer["conditions"] if offer else "") or ""
    if not text.strip():
        return "Oferta nie ma opisu warunków — dodaj je ręcznie."
    if not settings.ai_enabled or settings.invest_daily_calls <= 0:
        return "Podpowiedzi AI są wyłączone — dodaj warunki ręcznie."
    if int(suggest.usage(conn, today, USAGE_KEY).get("calls", 0)) >= settings.invest_daily_calls:
        return "Dobowy limit zapytań do AI wyczerpany — dodaj warunki ręcznie."
    try:
        result = await suggest.metered_call(
            conn,
            settings,
            today,
            call,
            key=USAGE_KEY,
            prompt=build_prompt(text),
            schema=SCHEMA,
            schema_name=SCHEMA_NAME,
        )
    except AIError:
        return "AI nie odpowiedziało — dodaj warunki ręcznie."
    found = parse_proposal(result)
    added = 0
    try:
        if found.bonus is not None and not t["bonus"]:
            set_bonus(conn, track_id, str(found.bonus))
    except PiggyError:
        pass  # premia od modelu poza zakresem — użytkownik wpisze ją ręcznie
    for kind, label, target in found.conditions:
        try:
            add_condition(
                conn, track_id, kind, label, None if target is None else str(target), proposed=True
            )
        except PiggyError:
            continue
        added += 1
    return None if added else "AI nie znalazło warunków — dodaj je ręcznie."
