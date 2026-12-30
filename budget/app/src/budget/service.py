"""Usługa add-onu: synchronizacja (harmonogram i na żądanie), encje MQTT, powiadomienia.

Wszystko działa w jednej pętli asyncio (panel, harmonogram, MQTT) i korzysta z jednego
połączenia SQLite — bez wątków, więc bez blokad bazy. Przebiegi synchronizacji są
serializowane blokadą.
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from collections.abc import Awaitable, Callable, Iterable, Iterator
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from functools import partial
from itertools import chain
from zoneinfo import ZoneInfo

import httpx

from budget import (
    alerts,
    fx,
    ha_publisher,
    health,
    inbox,
    invest,
    invest_blogs,
    invest_sources,
    invest_why,
    invoice_link,
    invoices,
    ledger,
    lidl_link,
    loan,
    loan_compare,
    loan_sim,
    networth,
    notifications,
    promo_watch,
    promo_watch_velo,
    rate_history,
    refunds,
    savings,
    sessions,
    stocks,
    summary,
    sync_service,
    warranty,
    wibor,
    year,
)
from budget import forecast as forecast_mod
from budget.categorize import engine as categorize
from budget.eb_client import EBClient, EBError, PsuHeaders
from budget.ha_client import HAClient, HAError
from budget.logging_utils import describe
from budget.recurring import detect
from budget.settings import Settings, SettingsError, resolve_private_key_path
from budget.snapshot import Snapshot
from budget.storage import db
from budget.suggest import engine as suggest
from budget.sync_service import SyncResult

log = logging.getLogger(__name__)
REFUND_PUSH_FROM = 8  # godzina: po północy poranna synchronizacja może jeszcze przynieść wpływ
PAYDAY_PUSH_DAYS = 3  # wypłata wykryta przy synchronizacji bywa o dzień spóźniona
PUSHED_KEY = "alerts_pushed"  # kv (M39 E2): {str(txn_id): data transakcji ISO} wysłanych pushy

SESSION_CHECK_EVERY = timedelta(hours=6)
LOOP_PAUSE = 300  # s — przerwa po nieoczekiwanym błędzie pętli w tle
SOURCE_RETRIES = (300, 900, 3600)  # s — kolejne ponowienia nieudanych odczytów po porannym
RATE_RETRY = 3600  # s — ponowny odczyt notowania w dniu zmiany stopy kredytu (M41 E5b)
REFRESH_DEBOUNCE = 2.0  # s — seria zapisów w panelu = jedno odświeżenie encji
MIDNIGHT_OFFSET = timedelta(seconds=5)


def next_midnight(now: datetime) -> datetime:
    """Najbliższa północ (+ chwila) w strefie `now` — nowy „na dzień” i nowy miesiąc encji Flex."""
    day = now.date() + timedelta(days=1)
    return datetime.combine(day, time(), tzinfo=now.tzinfo) + MIDNIGHT_OFFSET


# karta do wysłania, opis do logu, zapis „wysłane”
Push = tuple[inbox.Item, str, Callable[[], None]]


class ServiceError(Exception):
    """Komunikat dla użytkownika panelu."""


class Service:
    def __init__(
        self,
        settings: Settings,
        conn: sqlite3.Connection,
        ha: HAClient,
        *,
        tz: ZoneInfo,
        eb_base_url: str | None = None,
    ) -> None:
        self.settings = settings
        self.conn = conn
        self.ha = ha
        self.tz = tz
        self.publisher: ha_publisher.Publisher | None = None
        self.notifier = notifications.Notifier(ha, notify_service=settings.notify_service)
        self.lock = asyncio.Lock()
        self.last_result: SyncResult | None = None
        self.summary_retry = False
        self.ai_lock = asyncio.Lock()
        self.push_lock = asyncio.Lock()
        self._ai_task: asyncio.Task[None] | None = None
        self._refresh_task: asyncio.Task[None] | None = None
        self._wibor_tasks: set[asyncio.Task[None]] = set()
        self.wibor_lock = asyncio.Lock()
        self.blog_lock = asyncio.Lock()  # limit dobowy blogów liczy jeden przebieg naraz
        self._refreshing: set[str] = set()  # źródła odświeżane właśnie z panelu
        self.balance_memo = inbox.BalanceMemo()
        self.forecast_memo = forecast_mod.ForecastMemo()
        self.year_memo = year.Memo()
        self.advice_memo = invest.AdviceMemo()
        self.preview_memo = summary.PreviewMemo()
        self.snapshot = Snapshot(conn)
        # data włączenia alertów (M39) zapisana przy starcie: zapis przy pierwszym dzwonku
        # unieważniłby migawkę w środku renderowania strony
        alerts.since(conn, self.now().date())
        self._eb_base_url = eb_base_url or settings.eb_base_url

    # --- Enable Banking ---------------------------------------------------------------------

    def missing_config(self) -> list[str]:
        """Czego brakuje do połączenia z Enable Banking (puste = gotowe)."""
        missing = []
        if not self.settings.eb_application_id:
            missing.append("identyfikator aplikacji (opcja eb_application_id)")
        if not self.settings.private_key_path.is_file():
            missing.append("klucz prywatny (.pem) — wgraj go na ekranie Bank")
        return missing

    def eb_client(self) -> EBClient:
        missing = self.missing_config()
        if missing:
            raise ServiceError("Brak konfiguracji: " + "; ".join(missing))
        try:
            pem = resolve_private_key_path(self.settings).read_bytes()
            return EBClient(self.settings.eb_application_id or "", pem, base_url=self._eb_base_url)
        except (SettingsError, ValueError) as exc:
            raise ServiceError(f"Klucz prywatny nieczytelny: {exc}") from exc

    # --- synchronizacja ---------------------------------------------------------------------

    def now(self) -> datetime:
        return datetime.now(self.tz)

    async def sync(
        self,
        trigger: str,
        *,
        psu: PsuHeaders | None = None,
        full: bool = False,
        only: str | None = None,
    ) -> SyncResult:
        async with self.lock, self.eb_client() as eb:
            result = await sync_service.sync(
                self.conn, eb, tz=self.tz, trigger=trigger, psu=psu, full=full, only=only
            )
        self.last_result = result
        self.link_lidl()
        await self.import_invoices()
        self.link_extras()
        self.detect_series()
        await self.refresh()
        await self.refresh_calendar()
        self.suggest_later()
        return result

    # --- paragony Lidl (M29) -------------------------------------------------------------------

    def link_lidl(self) -> lidl_link.MatchResult | None:
        """Dopasowanie paragonów z add-onu Lidl po synchronizacji; błąd jej nie zatrzymuje."""
        try:
            receipts = lidl_link.load(self.settings.lidl_receipts_path)
            with ledger.transaction(self.conn):
                result = lidl_link.match(self.conn, receipts)
                if result.linked:  # zwroty dziedziczą kategorię zakupu
                    categorize.recategorize(self.conn)
        except Exception:
            log.exception("Błąd dopasowania paragonów Lidl")
            return None
        if receipts:
            log.info(
                "Paragony Lidl: %d połączonych, %d do wyboru, %d bez płatności, %s zł poza spoż.",
                result.linked, result.ambiguous, result.unmatched, result.moved,
            )  # fmt: skip
        return result

    # --- faktury (M37) ------------------------------------------------------------------------

    def load_invoices(self) -> invoices.StoreResult | None:
        """Import faktur z plików źródeł i dopasowanie do płatności na zapisanych kursach; błąd nie
        zatrzymuje synchronizacji."""
        result = self._store_invoices()
        if result is not None:
            self.link_invoices()
            self.link_extras()
        return result

    async def import_invoices(self) -> invoices.StoreResult | None:
        """Jak `load_invoices`, ale przed dopasowaniem dociąga kursy NBP dla walut faktur."""
        result = self._store_invoices()
        if result is not None:
            await fx.refresh_invoices(self.conn, self.now().date())
            self.link_invoices()
        return result

    def _store_invoices(self) -> invoices.StoreResult | None:
        try:
            found = invoices.load(self.settings.invoices_dir)
            with ledger.transaction(self.conn):
                result = invoices.store(self.conn, found)
        except Exception:
            log.exception("Błąd importu faktur")
            return None
        if found:
            log.info(
                "Faktury: %d wczytanych, %d nowych, %d zmienionych",
                len(found), result.added, result.updated,
            )  # fmt: skip
        return result

    def link_invoices(self) -> None:
        """Dopasowanie faktur do płatności; błąd nie cofa importu."""
        try:
            with ledger.transaction(self.conn):
                result = invoice_link.match(self.conn)
        except Exception:
            log.exception("Błąd dopasowania faktur")
            return
        if result.linked or result.ambiguous or result.unmatched:
            log.info(
                "Faktury: %d połączonych, %d do wyboru, %d bez płatności",
                result.linked, result.ambiguous, result.unmatched,
            )  # fmt: skip

    # --- gwarancje i zwroty (M40) -------------------------------------------------------------

    def link_extras(self) -> None:
        """Propozycje gwarancji, oczekiwania z korekt i dopasowanie zwrotów; każdy krok osobno,
        błąd nie zatrzymuje pozostałych ani synchronizacji."""
        today = self.now().date()
        steps: tuple[Callable[[], int], ...] = (
            partial(warranty.propose, self.conn),
            partial(refunds.from_corrections, self.conn, today),
            partial(refunds.match, self.conn),
        )
        done = [0, 0, 0]
        for i, step in enumerate(steps):
            try:
                with ledger.transaction(self.conn):
                    done[i] = step()
            except Exception:
                log.exception("Błąd gwarancji i zwrotów")
        if any(done):
            log.info("Gwarancje: %d propozycji; zwroty z korekt: %d, dopasowanych: %d", *done)

    # --- płatności cykliczne (M5b) ------------------------------------------------------------

    def detect_series(self) -> list[detect.Proposal]:
        """Nowe propozycje serii po synchronizacji (lokalnie, ułamek sekundy); błąd nie
        zatrzymuje synchronizacji."""
        try:
            found = detect.run(self.conn, self.now().date())
        except Exception:
            log.exception("Błąd wykrywania płatności cyklicznych")
            return []
        if found:
            log.info("Nowe propozycje płatności cyklicznych: %d", len(found))
        return found

    # --- podpowiedzi AI (M4c) -----------------------------------------------------------------

    async def suggest(self) -> suggest.RunResult:
        """Podpowiedzi dla kolejki (jeden przebieg naraz)."""
        async with self.ai_lock:
            return await suggest.run(self.conn, self.settings, self.now().date())

    async def _suggest_quietly(self) -> None:
        try:
            await self.suggest()
        except Exception:  # podpowiedzi nie mogą zatrzymać add-onu
            log.exception("Nieoczekiwany błąd podpowiedzi AI")

    def suggest_later(self) -> None:
        """Przebieg w tle po synchronizacji — odpowiedź panelu nie czeka na router AI."""
        if not self.settings.ai_enabled or (self._ai_task and not self._ai_task.done()):
            return
        self._ai_task = asyncio.create_task(self._suggest_quietly())

    async def sync_from_button(self) -> None:
        """Przycisk w HA: bez danych użytkownika (PSU), więc w ramach limitu dziennego."""
        try:
            await self.sync("button")
        except ServiceError as exc:
            log.warning("Synchronizacja z przycisku: %s", describe(exc))

    async def scheduler(self) -> None:
        while True:
            try:
                at = sync_service.next_run(self.now(), self.settings.sync_times)
                log.info("Następna synchronizacja: %s", at.strftime("%Y-%m-%d %H:%M"))
                await asyncio.sleep(max((at - self.now()).total_seconds(), 1))
                try:
                    await self.sync("schedule")
                except ServiceError as exc:
                    log.warning("Synchronizacja pominięta: %s", describe(exc))
                    await self.refresh()
            except Exception:  # pętla harmonogramu nie może umrzeć
                log.exception("Błąd pętli synchronizacji")
                await asyncio.sleep(LOOP_PAUSE)

    async def session_watch(self) -> None:
        """Status zgody z `GET /sessions` (Enable Banking — bez limitu banku) co kilka godzin."""
        await asyncio.sleep(20)
        while True:
            await self.session_check()
            await asyncio.sleep(SESSION_CHECK_EVERY.total_seconds())

    async def session_check(self) -> None:
        """Jeden przebieg `session_watch` — nigdy nie rzuca, inaczej pętla umiera po cichu."""
        try:
            if not self.missing_config() and sessions.current(self.conn) is not None:
                try:
                    async with self.eb_client() as eb:
                        await sessions.refresh_status(self.conn, eb)
                except (EBError, ServiceError, OSError, httpx.HTTPError) as exc:
                    log.warning("Sprawdzenie zgody nieudane: %s", describe(exc))
                except Exception:
                    log.exception("Nieoczekiwany błąd sprawdzania zgody")
            await self.refresh()
        except Exception:  # pętla zgody nie może umrzeć
            log.exception("Błąd odświeżania encji po sprawdzeniu zgody")

    # --- podsumowania i kalendarz (M6) -------------------------------------------------------

    async def send_summary(self, msg: summary.Message) -> None:
        """Wysyłka przez `summary_notify_service`; rzuca `ServiceError`, gdy się nie da."""
        target = self.settings.summary_notify_service
        if not target:
            raise ServiceError("Podsumowania wyłączone — ustaw opcję summary_notify_service.")
        try:
            await self.ha.notify(target, msg.title, msg.text, self._click_data(msg.path))
        except HAError as exc:
            raise ServiceError(f"{target}: {exc}") from exc
        log.info("Podsumowanie %s (%s) wysłane do %s", msg.kind, msg.period, target)

    def _click_data(self, path: str | None) -> dict[str, str] | None:
        """Dane pusha: dotknięcie otwiera `path` w panelu."""
        url = self.notifier.panel_url
        if not url:
            return None
        url += path or ""
        return {"clickAction": url, "url": url}

    def _push_candidates(self, today: date) -> dict[int, alerts.Alert]:
        # `find` zwraca „double” po „large”, więc przy obu wygrywa podwójne obciążenie
        return {
            a.txn.id: a for a in alerts.find(self.snapshot, today) if a.kind in ("large", "double")
        }

    def _pushed(self) -> dict[str, str]:
        return db.kv_get(self.conn, PUSHED_KEY) or {}

    def _mark_pushed(self, found: Iterable[alerts.Alert], today: date) -> None:
        floor = today - timedelta(days=alerts.CARD_DAYS)
        pushed = self._pushed() | {str(a.txn.id): a.txn.day.isoformat() for a in found}
        pushed = {k: v for k, v in pushed.items() if date.fromisoformat(v) >= floor}
        db.kv_set(self.conn, PUSHED_KEY, pushed)

    def _push_error(self, target: str | None) -> None:
        if db.kv_get(self.conn, alerts.PUSH_ERROR_KEY) != target:  # zapis unieważnia migawkę
            db.kv_set(self.conn, alerts.PUSH_ERROR_KEY, target)

    def set_alert_min(self, value: int) -> None:
        """Zmiana progu z panelu: płatności, które łapie dopiero nowy próg, zostają w dzwonku
        bez pusha (obniżenie progu nie wysyła serii o dwóch tygodniach wstecz)."""
        today = self.now().date()
        before = self._push_candidates(today)
        alerts.set_min_amount(self.conn, value)
        new = [a for i, a in self._push_candidates(today).items() if i not in before]
        if new:
            self._mark_pushed(new, today)

    def _alert_pushes(self, today: date) -> Iterator[Push]:
        found = self._push_candidates(today)
        minimum = alerts.min_amount(self.conn)
        for txn_id, a in found.items():
            if str(txn_id) not in self._pushed():
                what = f"Alert wydatku ({a.kind}, transakcja {txn_id})"
                yield inbox.alert_item(a, minimum), what, partial(self._mark_pushed, [a], today)

    def _refund_pushes(self, today: date) -> Iterator[Push]:
        if self.now().hour < REFUND_PUSH_FROM:
            return
        for r in refunds.unpushed(self.conn, today):
            mark = partial(refunds.mark_pushed, self.conn, r.id, today)
            yield inbox.refund_item(r), f"Zaległy zwrot {r.id}", mark

    async def push_alerts(self) -> None:
        """Push o dużym wydatku i podwójnym obciążeniu (M39 E2), potem o zaległych zwrotach
        (M40 E2): raz na transakcję albo oczekiwanie, bez kart ukrytych i usuniętych w dzwonku.

        Nieudana wysyłka jest ponawiana przy następnym odświeżeniu i daje kartę w dzwonku. Błąd
        HTTP dotyczy jednej wiadomości, brak połączenia przerywa przebieg. Po przekroczeniu czasu
        odpowiedzi HA zwykle już przyjął wiadomość, więc nie ma ponowienia.
        """
        target = self.settings.alert_notify_service
        if not target:
            self._push_error(None)
            return
        async with self.push_lock:  # odświeżenia bywają równoległe
            today = self.now().date()
            await self._send_pushes(
                target, chain(self._alert_pushes(today), self._refund_pushes(today))
            )

    async def _send_pushes(self, target: str, pushes: Iterable[Push]) -> None:
        for item, what, mark in pushes:
            if not inbox.visible(self.conn, [item]):
                continue
            try:
                data = self._click_data(item.link)
                await self.ha.notify(target, item.title, item.detail, data)
            except HAError as exc:
                log.warning("%s do %s: %s", what, target, exc)
                if exc.timed_out:
                    mark()
                    break
                self._push_error(target)
                if exc.status is None:
                    break
                continue
            mark()
            self._push_error(None)

    async def send_due_summaries(self) -> None:
        """Jeden przebieg `summaries` — nigdy nie rzuca. Nieudana wiadomość nie zatrzymuje
        pozostałych i ustawia `summary_retry` (ponowienie za godzinę); po przekroczeniu czasu
        odpowiedzi HA zwykle już ją przyjął, więc nie ma ponowienia."""
        if not self.settings.summary_notify_service or not self.ha.available:
            return
        try:
            async with self.lock:  # poranna synchronizacja najpierw
                due = summary.due(
                    self.snapshot,
                    self.now(),
                    self.invest_due,
                    self.settings.loan_rate_alert_pp,
                )
            self.summary_retry = False  # dopiero po `due`: jego błąd nie kasuje ponowienia
            for msg in due:
                try:
                    await self.send_summary(msg)
                except ServiceError as exc:
                    error = exc.__cause__
                    if isinstance(error, HAError) and error.timed_out:
                        log.warning(
                            "Podsumowanie %s bez odpowiedzi HA, uznane za wysłane", msg.kind
                        )
                    else:
                        log.warning("Podsumowanie %s niewysłane: %s", msg.kind, describe(exc))
                        self.summary_retry = True
                        if isinstance(error, HAError) and error.status is None:
                            break  # HA nieosiągalne
                        continue
                summary.mark_sent(self.conn, msg)
        except Exception:
            log.exception("Błąd podsumowania")

    async def watch_promo(self) -> None:
        """Odczyt regulaminu promocji Profit (M10 E7) — tylko gdy jest konto oszczędnościowe."""
        if savings.all_accounts(self.conn):
            await promo_watch.refresh(self.conn, self.now())

    async def watch_promo_velo(self) -> None:
        """Odczyt regulaminu promocji Velobanku (M32 E3) — raz na obieg pętli podsumowań."""
        try:
            await promo_watch_velo.refresh(self.conn, self.now())
        except Exception:  # pętla podsumowań nie może umrzeć
            log.exception("Monitor regulaminu Velobanku padł")

    async def watch_wibor(self, only: str | None = None) -> None:
        """Odczyt notowań każdego wskaźnika, na którym jest kredyt (M9 E4, M41 E2), potem
        przeliczenie kredytów po zmianie stopy (M41 E3b). `only` — jeden wskaźnik (panel)."""
        async with self.wibor_lock:  # `wibor.refresh` czyta, czeka na sieć i nadpisuje
            loans = loan.all_loans(self.conn)
            today = self.now().date()
            compared = loan_compare.fixing_days(self.conn, loans, today)
            used = {lo.reference_index for lo in loans} | compared.keys()
            for index in sorted(used if only is None else used & {only}):
                wanted = [
                    wibor.fixing_day(d, index)
                    for lo in loans
                    if lo.reference_index == index and lo.rate_reset_date
                    for d in (*loan_sim.reset_dates(lo, today), *loan_sim.due_resets(lo, today))
                    if d
                ]
                # dni porównań na końcu: `wibor.refresh` przerywa na pierwszym błędzie
                wanted += compared.get(index, [])
                await wibor.refresh(self.conn, self.now(), index, list(dict.fromkeys(wanted)))
            try:
                if loan_sim.reprice(self.conn, today):
                    self.refresh_soon()
            except Exception:  # pętla podsumowań nie może umrzeć
                log.exception("Przeliczenie kredytu nieudane")

    def watch_wibor_soon(self) -> None:
        """Notowania w tle po zapisie kredytu z porównaniem — zapis nie czeka na sieć. Każdy zapis
        dostaje własny odczyt, bo trwający mógł wczytać kredyty sprzed niego."""
        task = asyncio.create_task(self._watch_wibor_quietly())
        self._wibor_tasks.add(task)
        task.add_done_callback(self._wibor_tasks.discard)

    async def _watch_wibor_quietly(self) -> None:
        try:
            await self.watch_wibor()
        except Exception:  # odczyt w tle nie może zatrzymać add-onu
            log.exception("Odczyt notowań po zapisie kredytu nieudany")

    async def watch_rate_history(self) -> None:
        """Historia stóp do wykresu na ekranie Kredyt (M41 E5) — tylko gdy jest kredyt."""
        try:
            if loan.all_loans(self.conn):
                await rate_history.refresh(self.conn, self.now())
        except Exception:  # pętla podsumowań nie może umrzeć
            log.exception("Błąd historii stóp")

    async def watch_invest(self) -> None:
        """Oferty obligacji, rankingu i blogów (M22 E2/E3) — raz na dobę, mimo restartów."""
        now = self.now()
        try:
            due = invest_sources.due(self.conn, now)
            # błąd po „odśwież” jednej części nie rusza `checked`, więc `due` go nie widzi
            if due or self._read_failed(invest_sources.KEY):
                await invest_sources.refresh(self.conn, now)
            if due or self._read_failed(invest_blogs.KEY):
                async with self.blog_lock:
                    await invest_blogs.refresh(self.conn, self.settings, now)
        except Exception:  # pętla podsumowań nie może umrzeć
            log.exception("Błąd odczytu ofert inwestycyjnych")

    # --- zdrowie danych (E5) -----------------------------------------------------------------

    def source_rows(self) -> list[health.Source]:
        return health.rows(self.conn, self.settings, self.now())

    def _source_row(self, key: str) -> health.Source | None:
        return next((r for r in self.source_rows() if r.key == key), None)

    async def refresh_source(self, key: str, psu: PsuHeaders | None = None) -> tuple[str, str]:
        """Odczyt jednego źródła na żądanie, z pominięciem „raz na dobę”: (poziom, komunikat)."""
        row = self._source_row(key)
        if row is None:
            return "error", "Nieznane źródło."
        busy = key in self._refreshing or bool(row.bank and self.lock.locked())
        if busy:
            return "warn", f"{row.label}: odczyt już trwa."
        self._refreshing.add(key)
        try:
            if row.bank:
                return await self._refresh_bank(row, psu)
            return await self._refresh_other(row)
        finally:
            self._refreshing.discard(key)

    async def _refresh_bank(self, row: health.Source, psu: PsuHeaders | None) -> tuple[str, str]:
        try:
            result = await self.sync("panel", psu=psu, only=row.bank)
        except ServiceError as exc:
            return "error", f"{row.label}: nie udało się odświeżyć — {exc}"
        if result.ok:
            return "ok", f"{row.label}: odświeżone."
        why = result.detail or result.status
        if result.status == "partial":
            return "warn", f"{row.label}: odświeżone częściowo — {why}"
        return "error", f"{row.label}: nie udało się odświeżyć — {why}"

    async def _refresh_other(self, row: health.Source) -> tuple[str, str]:
        started = self.now().replace(microsecond=0)  # stempel NBP ma dokładność do sekundy
        kind, _, name = row.key.partition(":")
        try:
            if kind == "quotes":
                await self.watch_wibor(only=name)
            elif kind == "nbp":
                await fx.refresh(self.conn, started.date(), force=True)
            elif kind == "invest":
                await invest_sources.refresh(self.conn, self.now(), only=name)
            elif kind == "blogs":
                async with self.blog_lock:
                    await invest_blogs.refresh(self.conn, self.settings, self.now())
            elif kind == "promo_profit":
                await self.watch_promo()
            elif kind == "promo_velo":
                await self.watch_promo_velo()
        except Exception:
            log.exception("Odświeżenie źródła %s nieudane", row.key)
        after = self._source_row(row.key)
        if after and not after.error and after.last_ok and after.last_ok >= started:
            return "ok", f"{row.label}: odświeżone."
        why = f" — {after.error}" if after and after.error else ""
        return "error", f"{row.label}: nie udało się odświeżyć{why}"

    def invest_advice(self) -> invest.Advice | None:
        """Rekomendacja agenta inwestycyjnego (M22 E4); błąd nie blokuje podsumowań."""
        try:
            return self.advice_memo.get(
                self.snapshot, self.forecast(), self.year_projection(), self.now().date()
            )
        except Exception:
            log.exception("Rekomendacja agenta inwestycyjnego nieudana")
            return None

    def invest_due(self) -> summary.Message | None:
        """Push agenta inwestycyjnego po wypłacie (do `PAYDAY_PUSH_DAYS` dni po jej wykryciu, raz
        na wypłatę); poza oknem bez liczenia rekomendacji."""
        fc = self.forecast()
        today = self.now().date()
        if (
            fc is None
            or fc.period_start is None
            or not 0 <= (today - fc.period_start).days <= PAYDAY_PUSH_DAYS
        ):
            return None
        adv = self.invest_advice()
        return (
            summary.invest_message(adv, invest_why.text(self.conn, adv, self.snapshot))
            if adv
            else None
        )

    async def watch_invest_why(self) -> None:
        """Uzasadnienie rekomendacji od modelu — tylko po zmianie rekomendacji (M22 E4)."""
        adv = self.invest_advice()
        try:
            if adv:
                await invest_why.refresh(self.conn, self.settings, adv, self.now())
        except Exception:  # pętla podsumowań nie może umrzeć
            log.exception("Błąd uzasadnienia rekomendacji")

    def awaiting_rate(self) -> bool:
        """Dzień zmiany stopy bez notowania (M41 E5b): pętla sprawdza je co godzinę."""
        try:
            today = self.now().date()
            return any(
                loan_sim.awaiting_quote(self.conn, lo, today, summary.LOAN_RESET_DAYS)
                for lo in loan.all_loans(self.conn)
            )
        except Exception:  # pętla podsumowań nie może umrzeć
            log.exception("Błąd sprawdzania zmiany stopy kredytu")
            return False

    async def summaries(self) -> None:
        """Podsumowania o `summary.SEND_AT`; zaległe z dzisiaj zaraz po starcie. Gdy zmiana stopy
        kredytu czeka na notowanie albo wysyłka się nie udała, dochodzą godzinne obiegi z samym
        notowaniem i pushami."""
        morning: datetime | None = None  # pora następnego pełnego obiegu
        retries: list[int] = []
        retry = False  # czy ten obieg to zaplanowane ponowienie źródeł
        while True:
            try:
                now = self.now()
                full = morning is None or now >= morning
                if full:
                    morning = summary.next_send(now)
                    retries = list(SOURCE_RETRIES)
                    await self.watch_promo()
                    await self.watch_promo_velo()
                elif retry:
                    await self.retry_sources()
                try:
                    await self.watch_wibor()
                except Exception:  # zepsute dane kredytu nie mogą zatrzymać pushy
                    log.exception("Błąd pętli podsumowań: notowania")
                if full:
                    await self.watch_invest()
                    await self.watch_invest_why()
                await self.send_due_summaries()
                if full:
                    await self.watch_rate_history()  # po pushach: za pierwszym razem ok. 2 min
                assert morning is not None
                wait = morning.timestamp() - self.now().timestamp()
                if self.summary_retry or self.awaiting_rate():
                    wait = min(wait, RATE_RETRY)
                retry = bool(retries) and retries[0] <= wait and self.sources_failed()
                if retry:
                    wait = retries.pop(0)
            except Exception:  # pętla podsumowań nie może umrzeć
                log.exception("Błąd pętli podsumowań")
                wait = LOOP_PAUSE
            await asyncio.sleep(max(wait, 1))

    def _read_failed(self, *keys: str) -> bool:
        """Błąd wart szybkiego ponowienia; `retry: False` — źródło czeka do rana."""
        states = (db.kv_get(self.conn, key) or {} for key in keys)
        return any(state.get("error") and state.get("retry", True) for state in states)

    def _retryable(self) -> list[tuple[tuple[str, ...], Callable[[], Awaitable[None]]]]:
        """Stan w `kv` → strażnik, który go odświeża (notowania czyta każdy obieg)."""
        return [
            ((promo_watch.KEY,), self.watch_promo),
            ((promo_watch_velo.KEY,), self.watch_promo_velo),
            ((invest_sources.KEY, invest_blogs.KEY), self.watch_invest),
            (tuple(rate_history.key(i) for i in wibor.SOURCES), self.watch_rate_history),
        ]

    def sources_failed(self) -> bool:
        quotes = tuple(source.key for source in wibor.SOURCES.values())
        return self._read_failed(*quotes, *(k for keys, _ in self._retryable() for k in keys))

    async def retry_sources(self) -> None:
        for keys, watch in self._retryable():
            if self._read_failed(*keys):
                await watch()

    async def refresh_calendar(self) -> None:
        """Remote Calendar w HA pobiera ICS raz na dobę — po synchronizacji wcześniej."""
        if not self.settings.calendar_entity or not self.ha.available:
            return
        try:
            await self.ha.update_entity(self.settings.calendar_entity)
        except HAError as exc:
            log.warning("Odświeżenie %s nieudane: %s", self.settings.calendar_entity, exc)

    # --- HA ---------------------------------------------------------------------------------

    def manual_sync_needed(self) -> bool:
        return sync_service.manual_sync_needed(self.conn)

    def inbox_all(self) -> list[inbox.Item]:
        """Wszystkie karty dzwonka, także ręcznie ukryte."""
        return inbox.items(
            self.snapshot, self.now(), self.balance_memo, self.forecast(), self.settings
        )

    def inbox(self) -> list[inbox.Item]:
        """Karty dzwonka (panel i encja `sensor.budget_inbox`); bez ręcznie ukrytych."""
        return inbox.visible(self.conn, self.inbox_all())

    def forecast(self) -> forecast_mod.Forecast | None:
        """Prognoza do wypłaty dla dzwonka i encji; błąd prognozy nie blokuje reszty."""
        now = self.now()
        try:
            return self.forecast_memo.get(
                self.snapshot, now.date(), now, Decimal(self.settings.forecast_buffer)
            )
        except Exception:
            log.exception("Prognoza do wypłaty nieudana")
            return None

    def year_projection(self) -> year.Projection | None:
        """Prognoza roczna dla encji; błąd prognozy nie blokuje reszty."""
        now = self.now()
        try:
            return self.year_memo.get(
                self.snapshot, now.date(), Decimal(self.settings.forecast_buffer)
            )
        except Exception:
            log.exception("Prognoza roczna nieudana")
            return None

    def refresh_soon(self) -> None:
        """Odświeżenie encji w tle po zapisie w panelu (kwota, grupa, kategorie)."""
        if self._refresh_task and not self._refresh_task.done():
            return
        self._refresh_task = asyncio.create_task(self._refresh_later())

    async def _refresh_later(self) -> None:
        await asyncio.sleep(REFRESH_DEBOUNCE)
        try:
            await self.refresh()
        except Exception:  # odświeżenie w tle nie może zatrzymać add-onu
            log.exception("Błąd odświeżania encji")

    async def record_networth(self) -> None:
        """Migawka majątku netto (M26): kursy NBP, jednorazowe odtworzenie historii (gdy brak
        migawek), potem wpis na dziś; błąd nie zatrzymuje reszty."""
        today = self.now().date()
        try:
            await stocks.refresh(self.conn, self.ha, self.settings.stocks_entity_prefix, self.now())
        except Exception:
            log.exception("Odczyt akcji nieudany")
        try:
            await fx.refresh(self.conn, today)
            first = networth.first_day(self.conn)
            if first is not None and not networth.has_history(self.conn, today):
                await fx.refresh(self.conn, today, since=first)
                if fx.covers(self.conn, first):  # bez kursów EUR wyszłoby 0 zł; ponowimy jutro
                    networth.backfill(self.conn, today)
                else:
                    log.warning("Historia majątku czeka na kursy NBP")
            try:
                await stocks.backfill_history(
                    self.conn, self.ha, self.settings.stocks_entity_prefix, today
                )
            except Exception:
                log.exception("Historia akcji nieudana")
            adv = self.invest_advice()
            spend = adv.inputs.spend if adv and adv.inputs.spend > 0 else None
            networth.save(self.conn, networth.compute(self.conn, today, spend, snap=self.snapshot))
        except Exception:
            log.exception("Migawka majątku netto nieudana")

    async def daily_tick(self) -> None:
        """Encje Flex zależą od dnia: odświeżenie tuż po północy (i migawka majątku netto)."""
        first = True
        failed = False
        while True:
            try:
                if not first and not failed:  # po starcie i po błędzie od razu
                    now = self.now()  # timestamp(): czas rzeczywisty także przy zmianie czasu
                    await asyncio.sleep(max(next_midnight(now).timestamp() - now.timestamp(), 1))
                await self.record_networth()
                if not first:
                    await self.refresh()
                failed = False
            except Exception:
                failed = True
                log.exception("Błąd odświeżania encji o północy")
                await asyncio.sleep(LOOP_PAUSE)
            first = False

    async def refresh(self) -> None:
        """Encje MQTT + powiadomienia z bieżącego stanu bazy."""
        now = self.now()
        try:
            await stocks.refresh(self.conn, self.ha, self.settings.stocks_entity_prefix, now)
        except Exception:
            log.exception("Odczyt akcji nieudany")
        if self.publisher is not None:
            await self.publisher.update(
                ha_publisher.build_entities(
                    self.snapshot,
                    now=now,
                    today=now.date(),
                    inbox_items=self.inbox(),
                    forecast=self.forecast(),
                    year_proj=self.year_projection(),
                )
            )
        if not self.ha.available:
            return
        ops = notifications.evaluate(
            sessions.current_all(self.conn),
            bank_failures=sync_service.bank_failures(self.conn),
            manual_sync_needed=self.manual_sync_needed(),
            warning_days=self.settings.consent_warning_days,
            now=now,
            failures_to_alert=sync_service.FAILURES_TO_ALERT,
        )
        try:
            await self.notifier.process(self.conn, ops, now)
        except Exception:  # powiadomienia nie mogą zatrzymać synchronizacji
            log.exception("Błąd przetwarzania powiadomień")
        try:
            await self.push_alerts()
        except Exception:  # push alertów nie może zatrzymać odświeżania
            log.exception("Błąd push-u alertów wydatków")
