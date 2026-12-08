"""Podsumowania na telefon (M6): tydzień w poniedziałek, zamknięcie miesiąca 1. dnia.

Cel: korekta wydatków w trakcie miesiąca — ile zostało z puli Flex i jak idzie tempo, na co
poszło w minionym tygodniu, co zejdzie z konta w najbliższych 7 dniach, ile czeka na przejrzenie.
Liczby z tych samych funkcji co panel (`flex.build`, `spending.sums`, `schedule.for_month`).
Kwoty w pełnych złotych — to wiadomość na telefon, nie wyciąg.

Wysyłka o `SEND_AT`; podsumowanie, które nie wyszło (add-on nie działał), wychodzi po starcie
tego samego dnia. Wysłane okresy w `kv` (`SENT_KEY`) — bez dubli po restarcie.
Tą samą drogą idzie przypomnienie o płatnościach kartą kredytową (M15, `card.REMIND_DAYS`)
i o spłacie karty przed terminem (M15 E4, `card.DUE_REMIND_DAYS`) — ta kwota z groszami.
"""

from __future__ import annotations

import logging
import sqlite3
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import ROUND_HALF_UP, Decimal

from budget import (
    card,
    flex,
    invest,
    loan,
    loan_sim,
    money,
    networth,
    promo_track,
    promo_watch,
    promo_watch_velo,
    recap,
    review,
    rotation,
    savings,
)
from budget.categorize import taxonomy
from budget.recurring import schedule
from budget.snapshot import Snapshot
from budget.spending import add_months, month_start, sums
from budget.storage.db import kv_get, kv_set

log = logging.getLogger(__name__)
SEND_AT = time(7, 0)
SENT_KEY = "summary_sent"
WEEKLY, MONTHLY, CARD, CARD_DUE = "weekly", "monthly", "card", "card_due"
YEARLY = "yearly"
PROMO = "savings_promo"
PROMO_WINDOW, PROMO_CONFIRM = "promo_window", "promo_confirm"
VELO_EDITION = "velo_edition"
LOAN_RESET = "loan_reset"
LOAN_DRIFT = "loan_drift"
INVEST = "invest_monthly"
LOAN_RESET_DAYS = (
    3  # powiadomienie o nowej stopie wychodzi najwcześniej dzień po zmianie, najdalej tyle dni
)
PROMO_PUSH_DAYS = (3, 1, 0)  # dni do początku okna badania sald, w które idzie push
UPCOMING_DAYS = 7
TOP = 3
MONTH_NAMES = (
    "styczeń",
    "luty",
    "marzec",
    "kwiecień",
    "maj",
    "czerwiec",
    "lipiec",
    "sierpień",
    "wrzesień",
    "październik",
    "listopad",
    "grudzień",
)


@dataclass(frozen=True)
class Message:
    kind: str  # WEEKLY | MONTHLY | CARD | CARD_DUE | f"{PROMO}_<id konta>"
    period: str  # znacznik wysłanego okresu: dzień poniedziałku, RRRR-MM albo RRRR-MM-<dni>
    title: str
    text: str
    path: str = ""  # podścieżka panelu, w którą prowadzi kliknięcie (np. "/recap?year=2026")


def zl(amount: Decimal) -> str:
    """`1234.56` → `1 235 zł` (twarda spacja w grupach i przed walutą)."""
    whole = int(abs(amount).quantize(Decimal(1), ROUND_HALF_UP))
    sign = "−" if amount < 0 and whole else ""
    return f"{sign}{whole:,}".replace(",", " ") + " zł"


def _short(d: date) -> str:
    return f"{d:%d.%m}"


def top_categories(
    snap: Snapshot, start: date, end: date, n: int = TOP
) -> list[tuple[str, Decimal]]:
    """Wydatki elastyczne netto okresu [start, end) po kategorii głównej, z „Bez kategorii”;
    jak „wydane” w budżecie Flex (serie liczone w puli pominięte)."""
    conn = snap.conn
    s = sums(conn, start, end, flex.pool_series(snap).skip)
    mains = {m.category.id: m.category.name for m in taxonomy.tree(conn)}
    by_main: dict[str, Decimal] = defaultdict(Decimal)
    for leaf in taxonomy.leaves(conn).values():
        acc = s.by_leaf.get(leaf.id)
        if acc is not None and leaf.flex_group == "flexible":
            by_main[mains.get(leaf.parent_id or 0, leaf.name)] -= acc.amount
    if s.unc_out.amount:
        by_main["Bez kategorii"] += s.unc_out.amount
    ranked = sorted(((k, v) for k, v in by_main.items() if v > 0), key=lambda kv: -kv[1])
    return ranked[:n]


def _top_line(label: str, top: list[tuple[str, Decimal]]) -> str:
    if not top:
        return f"{label}: brak wydatków elastycznych"
    return f"{label}: " + ", ".join(f"{name} {zl(v)}" for name, v in top)


def upcoming(snap: Snapshot, today: date, days: int = UPCOMING_DAYS) -> list[schedule.Due]:
    """Terminy wydatkowych serii do `today + days` (bez dzisiejszego +days), jeszcze
    niezapłacone — także spóźnione; od największej kwoty."""
    end = today + timedelta(days=days)
    months = {month_start(today), month_start(end - timedelta(days=1))}
    rows = [
        d
        for m in sorted(months)
        for d in schedule.for_month(snap, m, today).rows
        if d.series.direction == "out"
        and d.status in (schedule.EXPECTED, schedule.LATE)
        and d.due is not None
        and d.due < end
    ]
    return sorted(rows, key=lambda d: -d.series.expected_amount)


def _pool_lines(fm: flex.FlexMonth, today: date) -> list[str]:
    if fm.budget is None or fm.remaining is None:
        return [f"Wydane elastyczne: {zl(fm.spent)} (pula nieustawiona)"]
    lines = [f"Zostało {zl(fm.remaining)} z {zl(fm.budget)}"]
    if fm.per_day is not None:
        lines[0] += f" · {zl(fm.per_day)}/dzień"
    # Tempo do wczoraj: o 7:00 dzisiejsze wydatki dopiero się zaczynają
    expected = fm.budget * (today.day - 1) / fm.days_in_month
    diff = fm.charged - expected
    if abs(diff) < 1:
        lines.append("Tempo: zgodnie z planem")
    elif diff > 0:
        lines.append(f"Tempo: {zl(diff)} ponad plan")
    else:
        lines.append(f"Tempo: {zl(-diff)} poniżej planu")
    return lines


def weekly(snap: Snapshot, today: date) -> Message:
    """Podsumowanie minionego tygodnia (pon–nd przed `today`) i stan bieżącego miesiąca."""
    monday = today - timedelta(days=today.weekday())
    start, end = monday - timedelta(days=7), monday
    fm = flex.build(snap, month_start(today), today)
    lines = _pool_lines(fm, today)
    lines.append(_top_line("Tydzień", top_categories(snap, start, end)))
    due = upcoming(snap, today)
    if due:
        total = sum((d.series.expected_amount for d in due), Decimal(0))
        names = ", ".join(f"{d.series.name} {zl(d.series.expected_amount)}" for d in due[:TOP])
        more = f" i {len(due) - TOP} więcej" if len(due) > TOP else ""
        lines.append(f"W {UPCOMING_DAYS} dni zejdzie {zl(total)}: {names}{more}")
    else:
        lines.append(f"W {UPCOMING_DAYS} dni: brak płatności cyklicznych")
    lines.append(f"Do przejrzenia: {review.pending_count(snap.conn)}")
    title = f"Budżet — tydzień {_short(start)}–{_short(end - timedelta(days=1))}"
    return Message(WEEKLY, monday.isoformat(), title, "\n".join(lines))


def monthly(snap: Snapshot, today: date) -> Message:
    """Zamknięcie miesiąca poprzedzającego `today`."""
    month = add_months(month_start(today), -1)
    fm = flex.build(snap, month, today)
    name = f"{MONTH_NAMES[month.month - 1]} {month.year}"
    if fm.budget is None or fm.remaining is None:
        lines = [f"Wydane elastyczne: {zl(fm.spent)} (pula nieustawiona)"]
    else:
        spent = zl(fm.spent)
        if fm.non_monthly > 0:
            spent += f" + nieregularne {zl(fm.non_monthly)}"
        if fm.remaining >= 0:
            lines = [f"Wydane {spent} z {zl(fm.budget)} — zostało {zl(fm.remaining)}"]
        else:
            lines = [f"Wydane {spent} z {zl(fm.budget)} — ponad pulę o {zl(-fm.remaining)}"]
    lines.append(_top_line("Najwięcej", top_categories(snap, month, month_start(today))))
    lines.append(f"Do przejrzenia: {review.pending_count(snap.conn)}")
    lines += _networth_lines(snap, today)
    return Message(MONTHLY, f"{month:%Y-%m}", f"Budżet — {name}", "\n".join(lines))


def yearly(snap: Snapshot, today: date) -> Message | None:
    """Rok w liczbach za rok poprzedni (M25 E4); `None`, gdy księga nie ma tam danych."""
    year = today.year - 1
    r = recap.build(snap.conn, year, today)
    if not r.income and not r.expenses:
        return None
    lines = [f"Wpływy {zl(r.income)}, wydatki {zl(r.expenses)}"]
    if r.savings_rate is not None:
        lines.append(
            f"Stopa oszczędności: {(r.savings_rate * 100).quantize(Decimal(1), ROUND_HALF_UP)}%"
        )
    changes = r.rises + r.falls
    if changes:
        big = max(changes, key=lambda c: abs(c.delta))
        sign = "+" if big.delta > 0 else "−"
        lines.append(f"Największa zmiana: {big.category.name} {sign}{zl(abs(big.delta))} r/r")
    if r.merchants:
        top = r.merchants[0]
        lines.append(f"Sprzedawca roku: {top.label} {zl(top.amount)} ({top.count} transakcji)")
    return Message(
        YEARLY, str(year), f"Budżet — rok {year}", "\n".join(lines), f"/recap?year={year}"
    )


def _networth_lines(snap: Snapshot, today: date) -> list[str]:
    """Majątek netto z m/m i przypomnienie o przeterminowanych wartościach (M26 E4)."""
    try:
        nw = networth.compute(snap.conn, today, snap=snap)
        mom = networth.change(snap.conn, nw.total, today, 30)
    except Exception:
        return []
    if not nw.components:
        return []
    line = f"Majątek netto: {zl(nw.total)}"
    if mom is not None:
        line += f" ({'+' if mom.delta >= 0 else '−'}{zl(abs(mom.delta))} m/m)"
    lines = [line]
    if nw.stale:
        names = ", ".join(c.name for c in nw.stale)
        lines.append(f"Zaktualizuj wartość: {names} (starsza niż {networth.STALE_DAYS} dni)")
    return lines


def card_reminder(cm: card.CardMonth, today: date) -> Message:
    """Przypomnienie o płatnościach kartą kredytową (M15; licznik wspólny albo per osoba)."""
    end = _short(cm.last_day)
    if cm.shared:
        title = f"Karta kredytowa — {cm.count}/{cm.threshold}"
        lines = [
            f"Brakuje {cm.missing} z {cm.threshold} płatności kartą — miesiąc kończy się {end}, "
            "bez nich bank pobierze opłatę za kartę.",
            "BLIK się nie liczy; bank liczy kartę główną i dodatkową osobno.",
        ]
    else:
        title = "Karta kredytowa — " + (
            "brakuje płatności" if cm.missing else "płatności do przypisania"
        )
        lines = [
            " · ".join(
                f"{h.name}: {h.count}/{h.threshold}"
                + (f" (brakuje {h.missing})" if h.missing else "")
                for h in cm.holders
            )
        ]
        if cm.unassigned:
            lines.append(
                f"Do przypisania: {cm.unassigned} — nieprzypisana płatność nie liczy się nikomu."
            )
        lines.append(
            f"Miesiąc kończy się {end}; bez {cm.threshold} płatności bank pobierze opłatę za kartę "
            "tej osoby. BLIK się nie liczy."
        )
    period = f"{cm.month:%Y-%m}-{card.days_to_end(today)}"
    return Message(CARD, period, title, "\n".join(lines))


def when(days: int) -> str:
    return {0: "dziś", 1: "jutro"}.get(days, f"za {days} dni")


def due_reminder(cd: card.CardDue) -> Message:
    """Przypomnienie o spłacie karty z zamkniętego cyklu przed terminem (M15 E4)."""
    cycle = MONTH_NAMES[add_months(cd.due, -1).month - 1]
    return Message(
        CARD_DUE,
        f"{cd.due:%Y-%m}-{cd.days_left}",
        f"Karta kredytowa — spłata do {_short(cd.due)}",
        f"Zostało {money.pl(cd.left, 'PLN')} z cyklu: {cycle}; termin {when(cd.days_left)}. "
        "Po terminie bank nalicza odsetki.",
    )


def income_state(income: promo_track.Condition) -> str:
    """Ile wpłynęło w tym miesiącu wobec progu (kwoty co do grosza)."""
    target = money.pl(income.target or Decimal(0), "PLN")
    if income.progress is None:
        return f"potrzebny wpływ {target}; tego banku add-on nie liczy — sprawdź sam."
    return f"wpłynęło {money.pl(income.progress, 'PLN')} z {target} wymaganych w tym miesiącu."


def promo_track_messages(conn: sqlite3.Connection, today: date) -> list[Message]:
    """Push przed końcem promocji z niespełnionymi warunkami, w dni `card.REMIND_DAYS` (M22 E5)."""
    out = []
    for t in promo_track.tracks(conn, status="active", today=today):
        days = t.days_left(today)
        if t.steps:
            left = [c.label for c in t.conditions if not c.met]
            if left and days in promo_track.STEPS_REMIND_DAYS:
                out.append(
                    Message(
                        f"promo_track_{t.id}",
                        f"{t.end:%Y-%m-%d}-{days}",
                        f"{t.bank} — kroki do {_short(t.end)}",
                        f"{t.title}: termin {when(days)}. Zostało: {'; '.join(left)}.",
                    )
                )
            continue
        income = t.monthly_income
        if income and t.income_missing(today):
            out.append(
                Message(
                    f"promo_income_{t.id}",
                    f"{today:%Y-%m}",  # raz w miesiącu
                    f"{t.bank} — brakuje wpływu za {MONTH_NAMES[today.month - 1]}",
                    f"{t.title}: {income_state(income)}",
                )
            )
        counter = t.cashless
        if counter and days >= 0:
            if t.start <= today:  # przed startem edycji nic nie brakuje
                out += cashless_messages(t, counter, today, days)
            continue
        if income:
            continue
        if days < 0 and t.reward_missing:
            out.append(
                Message(
                    f"promo_reward_{t.id}",
                    f"{t.end:%Y-%m-%d}",  # jeden push po terminie
                    f"{t.bank} — nagroda nie przyszła",
                    f"{t.title}: termin minął {_short(t.end)}, a wpływu nagrody nie ma.",
                )
            )
            continue
        if t.met or days not in card.REMIND_DAYS:
            continue
        left = [c.label for c in t.conditions if not c.met]
        out.append(
            Message(
                f"promo_track_{t.id}",  # rodzaj per śledzenie (jeden okres na rodzaj)
                f"{t.end:%Y-%m-%d}-{days}",
                f"{t.bank} — promocja do {_short(t.end)}",
                f"Koniec {when(days)}. Zostało: {'; '.join(left) or 'dodaj warunki'}.",
            )
        )
    return out


def cashless_messages(
    t: promo_track.Track, counter: promo_track.Condition, today: date, days: int
) -> list[Message]:
    """Push edycji z licznikiem (M32 E2): 14/7/2 dni przed końcem oraz „brakuje N” w ostatnich
    7 dniach miesiąca; w dniu progu wychodzi tylko pierwszy z nich."""
    if counter.met:
        return []
    missing = counter.missing
    month = MONTH_NAMES[today.month - 1]
    tail = f"w {month} brakuje {missing} transakcji bezgotówkowych (karta, BLIK)."
    if days in promo_track.CASHLESS_REMIND_DAYS:
        return [
            Message(
                f"promo_track_{t.id}",
                f"{t.end:%Y-%m-%d}-{days}",
                f"{t.bank} — promocja do {_short(t.end)}",
                f"Koniec {when(days)}; {tail}",
            )
        ]
    left = card.days_to_end(today)
    if left < 7:
        return [
            Message(
                f"promo_cashless_{t.id}",
                f"{today:%Y-%m}-{left}",
                f"{t.bank} — brakuje {missing} transakcji",
                f"Miesiąc kończy się {when(left)}; {tail}",
            )
        ]
    return []


def rotation_messages(conn: sqlite3.Connection, today: date) -> list[Message]:
    """Push „dokąd przelać” (M32 E4) w progach 14/7/2 dni przed końcem promocji Velobanku;
    klucz deduplikacji per próg. Wstrzymana edycja = cisza (alarm daje dzwonek)."""
    rec = rotation.recommend(conn, today)
    if rec is None or rec.days_left not in promo_track.CASHLESS_REMIND_DAYS:
        return []
    return [
        Message(
            "rotation",
            f"{rec.ends_by:%Y-%m-%d}-{rec.days_left}",
            f"Velobank — przelej {zl(rec.amount)} na {rec.account}",
            rec.text,
        )
    ]


def _rate(x: float) -> str:
    return f"{x:g}".replace(".", ",") + "%"


def velo_edition_messages(watch: promo_watch_velo.Watch | None) -> list[Message]:
    """Push o nowej edycji promocji Velobanku (M32 E14); okres = etykieta, więc raz na edycję.
    Po „Widziałem" albo przy wstrzymaniu — cisza."""
    if watch is None or not watch.new_edition or watch.offer is None:
        return []
    o = watch.offer
    text = (
        f"Stawka {_rate(o.promo_rate)} (bez warunku {_rate(o.base_rate)}) "
        f"do {o.cap // 1000} tys. zł, "
        f"min. {o.min_transactions} transakcji w miesiącu. Wpłata nowych środków do "
        f"{o.join_until:%d.%m.%Y}, okres {o.days} dni. Sprawdź warunki w regulaminie."
    )
    return [
        Message(
            VELO_EDITION,
            o.label,
            f"Velobank — nowa edycja promocji {o.label}",
            text,
        )
    ]


def promo_reminder(acc: savings.Account, days: int) -> Message:
    """Przypomnienie o końcu promocyjnej stopy konta oszczędnościowego (M10 E3)."""
    assert acc.promo_until is not None
    return Message(
        f"{PROMO}_{acc.id}",  # rodzaj per konto — `mark_sent` pamięta jeden okres na rodzaj
        f"{acc.promo_until:%Y-%m-%d}-{days}",
        f"Konto oszczędnościowe — promocja do {_short(acc.promo_until)}",
        f"Stopa {acc.promo_rate}% kończy się {when(days)}, potem {acc.base_rate or 0}%. "
        "Sprawdź warunki i rozważ przeniesienie środków.",
    )


def _gap_note(gap: int | None) -> str:
    if gap is None or gap <= promo_watch.WINDOW_DAYS:
        return ""
    return (
        f" Uwaga: badanie wypadło {gap} dni przed końcem poprzedniej edycji (okno było za wąskie)."
    )


def _parked_note(parked: list[tuple[str, Decimal]] | None, ed: promo_watch.Edition) -> str:
    if not parked:
        return ""
    funds = ", ".join(f"{name} {zl(bal)}" for name, bal in parked)
    return f" Zaparkowane środki ({funds}) przenieś na Profit po {_short(ed.baseline)}."


def promo_messages(
    watch: promo_watch.Watch, today: date, parked: list[tuple[str, Decimal]] | None = None
) -> list[Message]:
    """Push o oknie badania sald następnej edycji Profit i o nowej edycji regulaminu (M10 E7)."""
    ed = watch.edition
    if ed is None:
        return []
    out = []
    start, end = ed.window()
    days = ed.days_to_window(today)
    if days in PROMO_PUSH_DAYS:
        out.append(
            Message(
                PROMO_WINDOW,
                f"{ed.number}-{days}",
                "Millennium Profit — wyzeruj KOP przed badaniem sald",
                f"Dzień badania sald edycji {ed.number + 1} wypadnie prawdopodobnie między "
                f"{_short(start)} a {_short(end)} (prognoza z poprzednich edycji; bank poda datę "
                f"dopiero po fakcie). Wyprowadź środki z KOP przed {_short(start)} i trzymaj 0 "
                f"do {_short(end)}; saldo rachunków PLN w tym dniu będzie progiem łącznym — "
                f"trzymaj je nisko.",
            )
        )
    if watch.pending_confirm == ed.number:
        out.append(
            Message(
                PROMO_CONFIRM,
                str(ed.number),
                f"Millennium Profit — edycja {ed.number}",
                f"Bank opublikował regulamin: dzień badania sald {_short(ed.baseline)}, "
                f"nowe środki wpłać po tym dniu, najpóźniej {_short(ed.deadline)} "
                f"(okres promocyjny {ed.days} dni)."
                + _gap_note(watch.gap)
                + _parked_note(parked, ed),
            )
        )
    return out


def loan_reset_message(lo: loan.Loan, fc: loan_sim.Forecast) -> Message:
    """Nowe oprocentowanie kredytu po zmianie wskaźnika (M9 E4): stawka, rata, co zrobić."""
    quote, rate = loan.fmt_rate(fc.wibor), loan.fmt_rate(fc.rate)
    return Message(
        f"{LOAN_RESET}_{lo.id}",  # rodzaj per kredyt — `mark_sent` pamięta jeden okres na rodzaj
        fc.reset.isoformat(),
        f"Kredyt: nowe oprocentowanie od {_short(fc.reset)}",
        f"{loan.INDEXES[fc.index]} {quote}% (notowanie z {_short(fc.quote_day)}), "
        f"oprocentowanie {rate}%. Rata ≈ {money.pl(fc.installment, 'PLN')} zamiast "
        f"{money.pl(fc.current, 'PLN')}. Sprawdź ratę w banku i zaktualizuj kredyt w panelu.",
    )


def _signed(value: Decimal, shown: str) -> str:
    return ("+" if value > 0 else "−") + shown


def _effect(value: Decimal) -> str:
    return _signed(value, money.pl(abs(value), "PLN")) if value else "bez zmian"


def loan_rate_day_message(lo: loan.Loan, day: loan_sim.RateDay) -> Message:
    """Dzień raty kredytu POLSTR 1M (M41 E5b): stopa, jej zmiana i skutek dla następnej raty;
    rodzaj i okres jak `loan_reset_message`, więc o jednej zmianie wychodzi jeden push."""
    rate = loan.fmt_rate(day.quote + lo.margin)
    diff = day.quote - day.previous
    change = f"{_signed(diff, loan.fmt_rate(abs(diff)))} p.p." if diff else "bez zmian"
    return Message(
        f"{LOAN_RESET}_{lo.id}",
        day.reset.isoformat(),
        f"Kredyt: od {_short(day.reset)} oprocentowanie {rate}%",
        f"{loan.INDEXES[lo.reference_index]} {loan.fmt_rate(day.quote)}% (notowanie z "
        f"{_short(day.quote_day)}) + marża {loan.fmt_rate(lo.margin)}%, "
        f"oprocentowanie {rate}% ({change}). "
        f"Następna rata {_short(day.next.day)}: {money.pl(day.next.payment, 'PLN')} "
        f"({_effect(day.effect)}).",
    )


def loan_reset_messages(conn: sqlite3.Connection, today: date) -> list[Message]:
    out = []
    for lo in loan.all_loans(conn):
        fc = loan_sim.pending(conn, lo, today)
        if fc:
            if timedelta(0) < today - fc.reset <= timedelta(LOAN_RESET_DAYS):
                out.append(loan_reset_message(lo, fc))
        elif day := loan_sim.rate_day(conn, lo, today, LOAN_RESET_DAYS):
            out.append(loan_rate_day_message(lo, day))
    return out


def loan_drift_messages(conn: sqlite3.Connection, today: date, threshold: Decimal) -> list[Message]:
    """Duża zmiana wskaźnika w trakcie okresu (M41 E5b): rodzaj per kredyt i kierunek, okres =
    `<następny dzień zmiany>:<krok progu>`."""
    out = []
    for lo in loan.all_loans(conn):
        found = loan_sim.move(conn, lo, today, threshold, LOAN_RESET_DAYS)
        if found is None:
            continue
        index = loan.INDEXES[lo.reference_index]
        up = found.diff > 0
        diff = _signed(found.diff, loan.fmt_rate(abs(found.diff)))
        out.append(
            Message(
                f"{LOAN_DRIFT}_{lo.id}_{'up' if up else 'down'}",
                f"{found.reset.isoformat()}:{found.step}",
                f"Kredyt: {index} {'w górę' if up else 'w dół'} "
                f"o {loan.fmt_rate(abs(found.diff))} p.p.",
                f"{index} {loan.fmt_rate(found.quote)}% (notowanie z {_short(found.quote_day)}), "
                f"{diff} p.p. wobec stawki kredytu {loan.fmt_rate(lo.reference_rate)}%. "
                f"Gdyby tak zostało do {_short(found.reset)}, rata {_effect(found.effect)}.",
            )
        )
    return out


def _step_sent(last: str | None, period: str) -> bool:
    """Czy w tym samym okresie wyszedł już krok progu równy lub wyższy."""
    if not last:
        return False
    day, step = period.split(":")
    sent_day, sent_step = last.split(":")
    return sent_day == day and int(sent_step) >= int(step)


def invest_message(adv: invest.Advice, why: str | None = None) -> Message | None:
    """Po wypłacie: ile odłożyć i gdzie (M22 E4); None bez danych do rekomendacji."""
    rec = adv.rec
    if rec.state == "no_data" or adv.payday is None:
        return None
    if rec.state == "deficit":
        text = (
            "Nadwyżki brak: miesiąc zamyka się na "
            f"{zl(rec.surplus or Decimal(0))} po skarbonkach. Nie odkładaj nic nowego — "
            "sprawdź w panelu, czy to, co już leży, nie pracuje lepiej gdzie indziej."
        )
    else:
        lines = [
            f"{zl(p.amount)} → {p.option.label if p.option else 'dodaj konto albo ofertę'} "
            f"({invest.BUCKET_NAMES.get(p.bucket, 'cele')})"
            for p in rec.parts
        ]
        text = f"Odłóż {zl(rec.surplus or Decimal(0))}:\n" + "\n".join(lines)
    if why:
        text += "\n" + why
    return Message(INVEST, adv.payday.isoformat(), "Po wypłacie — co odłożyć", text)


def build(snap: Snapshot, kind: str, today: date) -> Message:
    return weekly(snap, today) if kind == WEEKLY else monthly(snap, today)


class PreviewMemo:
    """Podglądy podsumowań (ekran Status) po sygnaturze bazy i dniu — odświeżanie Status bez
    zapisu nie liczy ich od nowa (dwa `build` to ~370 ms na produkcji)."""

    def __init__(self) -> None:
        self._items: dict[str, tuple[tuple[object, ...], Message]] = {}

    def get(self, snap: Snapshot, kind: str, today: date) -> Message:
        key = (snap.signature(), today)
        hit = self._items.get(kind)
        if hit is not None and hit[0] == key:
            return hit[1]
        value = build(snap, kind, today)
        if not snap.conn.in_transaction:
            self._items[kind] = (key, value)
        return value


def due(
    snap: Snapshot,
    now: datetime,
    invest_due: Callable[[], Message | None] | None = None,
    loan_alert_pp: Decimal = Decimal(0),
) -> list[Message]:
    """Podsumowania do wysłania teraz: dziś termin, po `SEND_AT`, jeszcze nie wysłane.
    `invest_due` zwraca wiadomość agenta inwestycyjnego, jeśli dziś jest dzień wypłaty (M22 E4).
    `loan_alert_pp`: próg pusha o zmianie wskaźnika kredytu w p.p., 0 = wyłączony (M41 E5b)."""
    if now.time() < SEND_AT:
        return []
    today = now.date()
    sent = kv_get(snap.conn, SENT_KEY) or {}
    out = []
    if today.day == 1 and sent.get(MONTHLY) != f"{add_months(today, -1):%Y-%m}":
        out.append(monthly(snap, today))
    if today.month == 1 and today.day == 1 and sent.get(YEARLY) != str(today.year - 1):
        try:
            year_msg = yearly(snap, today)
        except Exception:  # błąd roczny nie może zabrać miesięcznego i tygodniowego
            log.exception("Podsumowanie roczne nieudane")
            year_msg = None
        if year_msg:
            out.append(year_msg)
    if today.weekday() == 0 and sent.get(WEEKLY) != today.isoformat():
        out.append(weekly(snap, today))
    cm = card.month_status(snap.conn, today) if card.remind_today(today) else None
    if cm and cm.needs_action:
        msg = card_reminder(cm, today)
        if sent.get(CARD) != msg.period:
            out.append(msg)
    cd = card.due_status(snap.conn, today)
    if cd and cd.left and cd.days_left in card.DUE_REMIND_DAYS:
        msg = due_reminder(cd)
        if sent.get(CARD_DUE) != msg.period:
            out.append(msg)
    for msg in promo_track_messages(snap.conn, today):
        if sent.get(msg.kind) != msg.period:
            out.append(msg)
    for msg in rotation_messages(snap.conn, today):
        if sent.get(msg.kind) != msg.period:
            out.append(msg)
    for msg in velo_edition_messages(promo_watch_velo.load(snap.conn)):
        if sent.get(msg.kind) != msg.period:
            out.append(msg)
    pay = invest_due() if invest_due else None
    if pay and sent.get(INVEST) != pay.period:
        out.append(pay)
    watch = promo_watch.load(snap.conn)
    parked = savings.parked(snap.conn, today) if watch and watch.pending_confirm else []
    for msg in promo_messages(watch, today, parked) if watch else []:
        if sent.get(msg.kind) != msg.period:
            out.append(msg)
    for msg in loan_reset_messages(snap.conn, today):
        if sent.get(msg.kind) != msg.period:
            out.append(msg)
    for msg in loan_drift_messages(snap.conn, today, loan_alert_pp):
        if not _step_sent(sent.get(msg.kind), msg.period):
            out.append(msg)
    for acc in savings.all_accounts(snap.conn):
        days = acc.promo_days_left(today)
        if days in savings.PROMO_REMIND_DAYS:
            msg = promo_reminder(acc, days)
            if sent.get(msg.kind) != msg.period:
                out.append(msg)
    return out


def mark_sent(conn: sqlite3.Connection, msg: Message) -> None:
    sent = kv_get(conn, SENT_KEY) or {}
    sent[msg.kind] = msg.period
    kv_set(conn, SENT_KEY, sent)


def next_send(now: datetime) -> datetime:
    """Najbliższa godzina `SEND_AT` po `now` (w strefie `now`)."""
    at = datetime.combine(now.date(), SEND_AT, tzinfo=now.tzinfo)
    return at if at > now else at + timedelta(days=1)
