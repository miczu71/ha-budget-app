"""Encje HA przez MQTT Discovery (SPEC §6.1: zakres M3 + budżet Flex z M5a + dzwonek z M5b).

Jedno urządzenie „Budżet Domowy”; dostępność przez LWT (`budget/availability`), konfiguracje
i stany retained. `default_entity_id` przypina entity_id (od HA 2026.4 `object_id` jest
ignorowane). Przycisk `sync_now` przychodzi tematem komend.

`build_entities()` jest czystą funkcją stanu księgi → encje (testowana bez brokera).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import sqlite3
from collections.abc import Callable, Coroutine, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from typing import Any

import aiomqtt

from budget import (
    __version__,
    card,
    flex,
    inbox,
    ledger,
    loan,
    loan_bank,
    loan_sim,
    money,
    networth,
    sessions,
    sync_service,
)
from budget import forecast as forecast_mod
from budget import year as year_mod
from budget.logging_utils import describe, mask_iban
from budget.recurring import schedule
from budget.snapshot import Snapshot
from budget.spending import month_start

log = logging.getLogger(__name__)

NODE = "budget"
DISCOVERY_PREFIX = "homeassistant"
AVAILABILITY_TOPIC = f"{NODE}/availability"
SYNC_NOW_TOPIC = f"{NODE}/cmd/sync_now"
DEVICE = {
    "identifiers": [NODE],
    "name": "Budżet Domowy",
    "manufacturer": "ha-budget-app",
    "model": "Add-on Home Assistant",
    "sw_version": __version__,
}
RECONNECT_DELAY = (5, 15, 60)
STATE_UNKNOWN = "None"  # HA MQTT: payload „None” = stan unknown


@dataclass(frozen=True)
class Entity:
    component: str
    key: str  # unikalny w urządzeniu: entity_id = <component>.budget_<key>
    config: dict[str, Any]
    state: str | None = None
    attributes: dict[str, Any] = field(default_factory=dict)

    @property
    def unique_id(self) -> str:
        return f"{NODE}_{self.key}"

    @property
    def state_topic(self) -> str:
        return f"{NODE}/{self.key}/state"

    @property
    def attributes_topic(self) -> str:
        return f"{NODE}/{self.key}/attributes"

    def discovery(self) -> tuple[str, dict[str, Any]]:
        payload: dict[str, Any] = {
            "unique_id": self.unique_id,
            "default_entity_id": f"{self.component}.{self.unique_id}",
            "device": DEVICE,
            "availability_topic": AVAILABILITY_TOPIC,
            **self.config,
        }
        if self.component != "button":
            payload["state_topic"] = self.state_topic
            payload["json_attributes_topic"] = self.attributes_topic
        return f"{DISCOVERY_PREFIX}/{self.component}/{self.unique_id}/config", payload


def _balance_key(kind: str, currency: str, taken: set[str], account_id: int) -> str:
    key = f"saldo_{kind}_{currency.lower()}"
    return f"{key}_{account_id}" if key in taken else key


def build_entities(
    snap: Snapshot,
    *,
    now: datetime,
    today: date,
    inbox_items: Sequence[inbox.Item] | None = None,
    forecast: forecast_mod.Forecast | None = None,
    year_proj: year_mod.Projection | None = None,
) -> list[Entity]:
    conn = snap.conn
    entities: list[Entity] = []
    taken: set[str] = set()
    for acc in conn.execute("SELECT * FROM account ORDER BY id").fetchall():
        snaps = ledger.latest_balances(conn, acc["id"])
        if not snaps:
            continue
        main = snaps.get("ITAV") or snaps.get("ITBD") or next(iter(snaps.values()))
        key = _balance_key(acc["kind"], acc["currency"], taken, int(acc["id"]))
        taken.add(key)
        label = acc["display_name"] or acc["product"] or f"Konto {acc['id']}"
        entities.append(
            Entity(
                "sensor",
                key,
                {
                    "name": f"Dostępne — {label}",
                    "device_class": "monetary",
                    "state_class": "total",
                    "unit_of_measurement": acc["currency"],
                    "suggested_display_precision": 2,
                    "icon": "mdi:credit-card" if acc["kind"] == "card" else "mdi:bank",
                },
                state=main["amount"],
                attributes={
                    "account": mask_iban(acc["iban"]),
                    "kind": acc["kind"],
                    "balance_type": main["balance_type"],
                    **{f"balance_{t.lower()}": r["amount"] for t, r in snaps.items()},
                    "reference_date": main["reference_date"],
                    "fetched_at": main["fetched_at"],
                },
            )
        )
    record = sessions.current(conn)
    all_records = sessions.current_all(conn)
    entities.append(
        Entity(
            "sensor",
            "consent_days_left",
            {"name": "Zgoda bankowa — dni", "unit_of_measurement": "d", "icon": "mdi:bank-check"},
            state=str(record.days_left(now)) if record and record.active else None,
            attributes={
                "valid_until": record.valid_until.isoformat() if record else None,
                "status": record.status if record else "brak połączenia",
                "bank": record.aspsp if record else None,
                "banks": {
                    r.aspsp: {
                        "days_left": r.days_left(now),
                        "status": r.status,
                        "valid_until": r.valid_until.isoformat(),
                    }
                    for r in all_records
                },
            },
        )
    )
    last = conn.execute("SELECT * FROM sync_log ORDER BY id DESC LIMIT 1").fetchone()
    last_ok = conn.execute(
        "SELECT finished_at FROM sync_log WHERE status IN ('ok', 'partial') "
        "ORDER BY id DESC LIMIT 1"
    ).fetchone()
    entities.append(
        Entity(
            "sensor",
            "last_sync",
            {"name": "Ostatnia synchronizacja", "device_class": "timestamp"},
            state=last_ok["finished_at"] if last_ok else None,
            attributes={
                "last_status": last["status"] if last else None,
                "last_attempt": last["finished_at"] if last else None,
                "new_transactions": last["new_txn"] if last else None,
                "detail": last["detail"] if last else None,
            },
        )
    )
    failures = sync_service.consecutive_failures(conn)
    per_bank = sync_service.bank_failures(conn)
    problem = (
        not all_records
        or any(not r.active for r in all_records)
        or failures > 0
        or any(per_bank.values())
    )
    entities.append(
        Entity(
            "binary_sensor",
            "sync_problem",
            {"name": "Problem z synchronizacją", "device_class": "problem"},
            state="ON" if problem else "OFF",
            attributes={"consecutive_failures": failures, "bank_failures": per_bank},
        )
    )
    entities.append(
        Entity(
            "sensor",
            "requests_today",
            {
                "name": "Zapytania do banku dziś (max na konto)",
                "entity_category": "diagnostic",
                "icon": "mdi:counter",
                "state_class": "measurement",
            },
            state=str(sync_service.max_requests_today(conn, today)),
            attributes={"limit": sync_service.DAILY_LIMIT, "day": today.isoformat()},
        )
    )
    entities += flex_entities(snap, today)
    entities += recurring_entities(snap, today)
    entities += card_entities(snap, today)
    entities += loan_entities(snap.conn, today)
    entities += forecast_entities(forecast)
    entities += year_entities(year_proj)
    entities += net_worth_entities(snap, forecast, year_proj, today)
    if inbox_items is not None:
        entities.append(inbox_entity(inbox_items))
    entities.append(
        Entity(
            "button",
            "sync_now",
            {
                "name": "Synchronizuj teraz",
                "command_topic": SYNC_NOW_TOPIC,
                "payload_press": "PRESS",
                "icon": "mdi:sync",
            },
        )
    )
    return entities


def inbox_entity(items: Sequence[inbox.Item]) -> Entity:
    """Dzwonek panelu (M5b): liczba kart; atrybut `items` — co czeka na decyzję."""
    return Entity(
        "sensor",
        "inbox",
        {"name": "Do decyzji w panelu", "icon": "mdi:bell-outline"},
        state=str(len(items)),
        attributes={
            "items": [
                {"kind": i.kind, "title": i.title, "count": i.count, "severity": i.severity}
                for i in items
            ]
        },
    )


def _amount(value: Decimal | None) -> str | None:
    return None if value is None else str(value.quantize(money.CENT))


def _flex_sensor(key: str, name: str, icon: str, state: str | None, **attrs: Any) -> Entity:
    config = {
        "name": name,
        "device_class": "monetary",  # bez state_class: bez statystyk długoterminowych (decyzja 10)
        "unit_of_measurement": "PLN",
        "suggested_display_precision": 2,
        "icon": icon,
    }
    return Entity("sensor", key, config, state=state, attributes=attrs)


def flex_entities(snap: Snapshot, today: date) -> list[Entity]:
    """Budżet Flex bieżącego miesiąca (M5a); bez puli: kwota/zostało/na dzień = unknown."""
    try:
        fm = flex.build(snap, month_start(today), today)
    except Exception:  # błąd budżetu nie może zablokować sald i statusu synchronizacji
        log.exception("Encje budżetu Flex pominięte")
        return []
    month = fm.month.strftime("%Y-%m")
    return [
        _flex_sensor(
            "flex_budget",
            "Budżet elastyczny",
            "mdi:wallet",
            _amount(fm.budget),
            source=fm.budget_source,
            budget_from=fm.budget_from.strftime("%Y-%m") if fm.budget_from else None,
            auto_amount=_amount(fm.auto.amount) if fm.auto else None,
            income_base=_amount(fm.auto.income) if fm.auto else None,
            bonus_excluded=_amount(fm.auto.bonus) if fm.auto else None,
            fixed_median=_amount(fm.auto.fixed) if fm.auto else None,
            fixed_series=_amount(fm.auto.fixed_series) if fm.auto else None,
            income_drop_pct=round(fm.auto.drop[1] * 100, 1) if fm.auto and fm.auto.drop else None,
            suggested=_amount(fm.suggested),
            month=month,
        ),
        _flex_sensor(
            "flex_spent",
            "Wydane elastyczne",
            "mdi:cash-minus",
            _amount(fm.spent),
            uncategorized_amount=_amount(fm.uncategorized),
            uncategorized_count=fm.uncategorized_count,
            other_currency=fm.other_currency,
            month=month,
        ),
        _flex_sensor(
            "flex_remaining",
            "Zostało na elastyczne",
            "mdi:cash-check",
            _amount(fm.remaining),
            per_day=_amount(fm.per_day),
            expected_today=_amount(fm.expected),
            over_pace=fm.over_pace,
            non_monthly=_amount(fm.charged - fm.spent),  # zwrot netto pomijany jak w charged
            used_pct=round(fm.used * 100, 1) if fm.budget else None,
            days_left=fm.days_left,
            month=month,
        ),
        _flex_sensor(
            "flex_per_day",
            "Elastyczne na dzień",
            "mdi:calendar-today",
            _amount(fm.per_day),
            days_left=fm.days_left,
        ),
    ]


def forecast_entities(fc: forecast_mod.Forecast | None) -> list[Entity]:
    """Prognoza „czy starczy do wypłaty” (M8 E2); bez sald rachunku nie ma encji."""
    if fc is None or fc.balances is None or fc.low_day is None:
        return []
    horizon = fc.horizon_end.isoformat()
    return [
        _flex_sensor(
            "forecast_free_now",
            "Wolne środki dziś",
            "mdi:cash-fast",
            _amount(fc.free_now),
            account_balance=_amount(fc.balances.account),
            card_debt=_amount(fc.balances.card_debt),
            card_debt_included=fc.card_debt_included,
            balances_at=fc.balances.fetched_at,
        ),
        _flex_sensor(
            "forecast_card_debt",
            "Zadłużenie karty kredytowej",
            "mdi:credit-card-clock",
            _amount(fc.balances.card_debt),
            included_in_forecast=fc.card_debt_included,
        ),
        _flex_sensor(
            "forecast_lowest",
            "Najniższe wolne środki przed wypłatą",
            "mdi:arrow-collapse-down",
            _amount(fc.low),
            date=fc.low_day.isoformat(),
            buffer=_amount(fc.buffer),
            horizon_end=horizon,
        ),
        _flex_sensor(
            "forecast_at_payday",
            "Wolne środki na dzień wypłaty",
            "mdi:calendar-check",
            _amount(fc.at_payday),
            payday=fc.payday.isoformat() if fc.payday else None,
            payday_series=fc.payday_series,
            horizon_end=horizon,
            series_out=_amount(fc.series_out),
            invoices_before=_amount(fc.bills_total),
            inflows_before=_amount(fc.inflows_total),
            payday_manual=fc.payday_manual,
            safe_per_day=_amount(fc.safe_per_day),
            period_start=fc.period_start.isoformat() if fc.period_start else None,
            spent_since_payday=_amount(fc.spent_since),
        ),
        Entity(
            "binary_sensor",
            "forecast_shortfall",
            {"name": "Zabraknie do wypłaty", "device_class": "problem"},
            state="ON" if fc.below_buffer else "OFF",
            attributes={
                "lowest": _amount(fc.low),
                "date": fc.low_day.isoformat(),
                "buffer": _amount(fc.buffer),
            },
        ),
    ]


def year_entities(proj: year_mod.Projection | None) -> list[Entity]:
    """Prognoza roczna (M18 E3): saldo na koniec horyzontu; bez salda rachunku nie ma encji."""
    if proj is None or not proj.months:
        return []
    deficit = proj.first_deficit
    return [
        _flex_sensor(
            "year_end",
            "Saldo na koniec horyzontu",
            "mdi:calendar-end",
            _amount(proj.end),
            horizon_end=proj.months[-1].month.strftime("%Y-%m"),
            first_deficit=deficit.strftime("%Y-%m") if deficit else None,
            max_flex=_amount(proj.max_flex),
            scenario_end=_amount(proj.scenario.end) if proj.scenario else None,
            buffer=_amount(proj.buffer),
        )
    ]


def card_entities(snap: Snapshot, today: date) -> list[Entity]:
    """Płatności kartą kredytową w bieżącym miesiącu (M15; stan łącznie, osoby w `holders`)
    i spłata zamkniętego cyklu (E4; bez migawki salda karty nie ma encji)."""
    cm = card.month_status(snap.conn, today)
    if cm is None:
        return []
    out = [
        Entity(
            "sensor",
            "card_purchases_month",
            {"name": "Płatności kartą kredytową w miesiącu", "icon": "mdi:credit-card-check"},
            state=str(cm.count),
            attributes={
                "threshold": cm.threshold,
                "missing": cm.missing,
                "month": cm.month.strftime("%Y-%m"),
                "holders": [
                    {"name": h.name, "count": h.count, "missing": h.missing}
                    for h in cm.holders
                    if not cm.shared
                ],
                "unassigned": cm.unassigned,
            },
        )
    ]
    cd = card.due_status(snap.conn, today)
    if cd is not None:
        out.append(
            _flex_sensor(
                "card_due",
                "Karta kredytowa — do spłaty",
                "mdi:credit-card-clock-outline",
                _amount(cd.left),
                due_date=cd.due.isoformat(),
                days_left=cd.days_left,
                overdue=cd.overdue,
                debt=_amount(cd.debt),
                available_bank=_amount(cd.available),
                limit=_amount(cd.limit),
                utilization=None if cd.utilization is None else round(cd.utilization * 100, 1),
            )
        )
    return out


def loan_entities(conn: sqlite3.Connection, today: date) -> list[Entity]:
    """Kapitał kredytu wg harmonogramu (M9 E2); pierwszy kredyt = `loan_principal`, kolejne z id."""
    out = []
    for n, lo in enumerate(loan.all_loans(conn)):
        sm = loan.summary(lo, loan_bank.effective(conn, lo), today)
        fc = loan_sim.forecast(conn, lo, today) or loan_sim.pending(conn, lo, today)
        out.append(
            _flex_sensor(
                "loan_principal" if n == 0 else f"loan_principal_{lo.id}",
                f"Kredyt: {lo.name} — kapitał",
                "mdi:home-city-outline",
                _amount(sm.principal),
                rate=str(lo.rate),
                reference_index=lo.reference_index,
                installment=_amount(sm.installment),
                installments_left=sm.count,
                payoff_date=sm.payoff.isoformat() if sm.payoff else None,
                interest_left=_amount(sm.interest_left),
                wibor=str(fc.wibor) if fc else None,
                wibor_date=fc.quote_day.isoformat() if fc else None,
                next_reset=fc.reset.isoformat() if fc else None,
                forecast_installment=_amount(fc.installment) if fc else None,
            )
        )
    return out


def net_worth_entities(
    snap: Snapshot, fc: forecast_mod.Forecast | None, proj: year_mod.Projection | None, today: date
) -> list[Entity]:
    """Majątek netto (M26 E4); bez żadnego składnika nie ma encji."""
    try:
        nw = networth.live(snap, fc, proj, today)
        mom = networth.change(snap.conn, nw.total, today, 30)
        yoy = networth.change(snap.conn, nw.total, today, 365)
    except Exception:  # błąd majątku nie może zablokować sald i statusu synchronizacji
        log.exception("Encja majątku netto pominięta")
        return []
    if not nw.components:
        return []
    return [
        _flex_sensor(
            "net_worth",
            "Majątek netto",
            "mdi:scale-balance",
            _amount(nw.total),
            assets=_amount(nw.assets),
            liabilities=_amount(nw.liabilities),
            loans=_amount(nw.loans),  # LTV = loans / assets (karta nie wchodzi)
            liquidity_months=None if nw.liquidity_months is None else str(nw.liquidity_months),
            ltv=None if nw.ltv is None else round(float(nw.ltv) * 100, 1),
            change_mom=_amount(mom.delta) if mom else None,
            change_yoy=_amount(yoy.delta) if yoy else None,
            stale=[c.name for c in nw.stale],
        )
    ]


def recurring_entities(snap: Snapshot, today: date) -> list[Entity]:
    """Płatności cykliczne bieżącego miesiąca (M5b E2): zapłacone / jeszcze zejdzie / wpłynie."""
    try:
        mv = schedule.for_month(snap, month_start(today), today)
    except Exception:  # błąd serii nie może zablokować sald i statusu synchronizacji
        log.exception("Encje płatności cyklicznych pominięte")
        return []
    month = mv.month.strftime("%Y-%m")

    def items(direction: str) -> list[dict[str, Any]]:
        return [
            {
                "name": d.series.name,
                "due": d.due.isoformat() if d.due else None,
                "amount": _amount(d.paid_amount if d.txns else d.series.expected_amount),
                "status": d.status,
            }
            for d in mv.rows
            if d.series.direction == direction
        ]

    def counts(direction: str) -> dict[str, int]:
        rows = [d for d in mv.rows if d.series.direction == direction]
        return {
            "paid_count": sum(d.status in (schedule.PAID, schedule.EXTRA) for d in rows),
            "expected_count": sum(d.status == schedule.EXPECTED for d in rows),
            "late_count": sum(d.status == schedule.LATE for d in rows),
        }

    return [
        _flex_sensor(
            "fixed_paid",
            "Cykliczne zapłacone",
            "mdi:calendar-check",
            _amount(mv.out_paid),
            month=month,
            items=items("out"),
            **counts("out"),
        ),
        _flex_sensor(
            "fixed_planned",
            "Cykliczne jeszcze zejdą",
            "mdi:calendar-clock",
            _amount(mv.out_planned),
            month=month,
        ),
        _flex_sensor(
            "income_planned",
            "Cykliczne wpływy jeszcze wpłyną",
            "mdi:calendar-arrow-right",
            _amount(mv.in_planned),
            month=month,
            received=_amount(mv.in_received),
            items=items("in"),
            **counts("in"),
        ),
    ]


class Publisher:
    """Połączenie z brokerem w tle, z ponawianiem; publikuje ostatni znany stan encji."""

    def __init__(
        self,
        *,
        host: str,
        port: int,
        username: str | None,
        password: str | None,
        on_sync_now: Callable[[], Coroutine[Any, Any, None]],
    ) -> None:
        self._params = {"hostname": host, "port": port, "username": username, "password": password}
        self._on_sync_now = on_sync_now
        self._client: aiomqtt.Client | None = None
        self._tasks: set[asyncio.Task[None]] = set()
        self._entities: list[Entity] = []
        self._published: dict[str, str] = {}  # temat discovery → ostatni payload

    @property
    def connected(self) -> bool:
        return self._client is not None

    async def run(self) -> None:
        attempt = 0
        while True:
            try:
                async with aiomqtt.Client(
                    **self._params,  # type: ignore[arg-type]
                    identifier="ha-budget-app",
                    will=aiomqtt.Will(AVAILABILITY_TOPIC, "offline", retain=True),
                ) as client:
                    self._client = client
                    self._published.clear()  # po ponownym połączeniu wszystko od nowa
                    attempt = 0
                    log.info("MQTT połączone")
                    await client.publish(AVAILABILITY_TOPIC, "online", retain=True)
                    await self._publish_all(client)
                    await client.subscribe(SYNC_NOW_TOPIC)
                    async for message in client.messages:
                        if str(message.topic) == SYNC_NOW_TOPIC:
                            task = asyncio.create_task(self._on_sync_now())
                            self._tasks.add(task)
                            task.add_done_callback(self._tasks.discard)
            except Exception as exc:  # pętla MQTT nie może umrzeć
                self._client = None
                delay = RECONNECT_DELAY[min(attempt, len(RECONNECT_DELAY) - 1)]
                attempt += 1
                if not isinstance(exc, aiomqtt.MqttError):
                    log.exception("Nieoczekiwany błąd MQTT")
                log.warning("MQTT rozłączone (%s) — ponowna próba za %d s", describe(exc), delay)
                await asyncio.sleep(delay)
            finally:
                self._client = None

    async def update(self, entities: list[Entity]) -> None:
        self._entities = entities
        if self._client is not None:
            try:
                await self._publish_all(self._client)
            except aiomqtt.MqttError as exc:
                log.warning("MQTT: publikacja nieudana (%s)", exc)

    async def _publish_all(self, client: aiomqtt.Client) -> None:
        for entity in self._entities:
            topic, payload = entity.discovery()
            body = json.dumps(payload, ensure_ascii=False, sort_keys=True)
            if self._published.get(topic) != body:  # zmiana konfiguracji (np. nazwa konta)
                await client.publish(topic, body, retain=True)
                self._published[topic] = body
            if entity.component == "button":
                continue
            await client.publish(
                entity.state_topic,
                entity.state if entity.state is not None else STATE_UNKNOWN,
                retain=True,
            )
            await client.publish(
                entity.attributes_topic,
                json.dumps(entity.attributes, ensure_ascii=False, default=str),
                retain=True,
            )

    async def offline(self) -> None:
        if self._client is not None:
            with contextlib.suppress(aiomqtt.MqttError):
                await self._client.publish(AVAILABILITY_TOPIC, "offline", retain=True)
