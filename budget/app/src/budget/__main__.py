"""Punkt wejścia add-onu (`python -m budget`): panel + harmonogram + MQTT w jednej pętli.

CLI deweloperskie pozostaje pod `python -m budget.cli`.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import signal
import sys
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import uvicorn

from budget import __version__, ha_publisher, ledger
from budget.categorize import engine as categorize
from budget.ha_client import HAClient
from budget.logging_utils import setup_logging
from budget.service import Service
from budget.settings import Settings, SettingsError, load_settings
from budget.storage import db
from budget.web.app import create_app

log = logging.getLogger("budget")

PORT = 8099
MQTT_WAIT = (10, 30, 60, 300, 3600)  # s — po restarcie hosta broker bywa gotowy po add-onie


async def run_mqtt(ha: HAClient, service: Service) -> None:
    """Czeka na usługę MQTT z Supervisora, potem trzyma połączenie."""
    attempt = 0
    while (mqtt := await ha.mqtt_service()) is None:
        if not ha.available:  # tryb deweloperski: brokera nie będzie
            return
        if not attempt:
            log.warning("Brak brokera MQTT — encje w HA poczekają, ponawiam")
        await asyncio.sleep(MQTT_WAIT[min(attempt, len(MQTT_WAIT) - 1)])
        attempt += 1
    service.publisher = ha_publisher.Publisher(
        host=str(mqtt["host"]),
        port=int(mqtt.get("port") or 1883),
        username=mqtt.get("username"),
        password=mqtt.get("password"),
        on_sync_now=service.sync_from_button,
    )
    if attempt:  # broker od razu: odświeży `session_watch` chwilę po starcie
        try:
            await service.refresh()  # encje czekają w publisherze na połączenie
        except Exception:
            log.exception("Błąd pierwszego odświeżenia encji")
    await service.publisher.run()


def report_task(task: asyncio.Task[None]) -> None:
    if not task.cancelled() and (exc := task.exception()) is not None:
        log.error("Zadanie w tle %s padło", task.get_name(), exc_info=exc)


def _timezone() -> ZoneInfo:
    try:
        return ZoneInfo(os.environ.get("TZ") or "Europe/Warsaw")
    except (ZoneInfoNotFoundError, ValueError):
        log.warning("Nieznana strefa TZ=%r — używam Europe/Warsaw", os.environ.get("TZ"))
        return ZoneInfo("Europe/Warsaw")


async def serve(settings: Settings) -> None:
    conn = db.connect(settings.db_path)
    # Słownik i silnik mogły się zmienić z wersją add-onu — kategorie liczone od nowa
    with ledger.transaction(conn):
        changed = categorize.recategorize(conn)
    log.info("Kategorie przeliczone (zmienionych transakcji: %d)", changed)
    ha = HAClient(os.environ.get("SUPERVISOR_TOKEN"))
    service = Service(settings, conn, ha, tz=_timezone())
    if (slug := await ha.self_slug()) is not None:
        service.notifier.panel_url = f"/app/{slug}"  # HA ≥ 2026.9: /hassio/ingress/ = 404
    service.link_lidl()  # paragony Lidl od razu po aktualizacji, nie dopiero po synchronizacji
    service.load_invoices()

    server = uvicorn.Server(
        uvicorn.Config(
            create_app(service, dev=settings.dev),
            host="0.0.0.0",  # dostęp ogranicza allowlista Ingress w aplikacji
            port=int(os.environ.get("BUDGET_PORT") or PORT),
            proxy_headers=False,  # adres klienta = proxy Ingress (allowlista)
            log_config=None,  # logi uvicorn idą przez nasz handler z redakcją
            log_level="warning",
            access_log=False,
        )
    )
    jobs = {
        "mqtt": run_mqtt(ha, service),
        "synchronizacja": service.scheduler(),
        "zgoda": service.session_watch(),
        "północ": service.daily_tick(),
        "podsumowania": service.summaries(),
    }
    tasks = [asyncio.create_task(job, name=name) for name, job in jobs.items()]
    for task in tasks:
        task.add_done_callback(report_task)
    log.info("Budżet Domowy %s — panel na porcie %d", __version__, server.config.port)
    try:
        await server.serve()
    finally:
        if service.publisher is not None:
            await service.publisher.offline()
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(Exception, asyncio.CancelledError):  # błąd już w logu
                await task
        await ha.aclose()
        conn.close()
        log.info("Zatrzymano")


def main() -> int:
    try:
        settings = load_settings()
    except SettingsError as exc:
        setup_logging()
        log.error("%s", exc)
        return 2
    setup_logging(settings.log_level)
    log.info("Konfiguracja: %s, dane: %s", settings.source, settings.data_dir)
    # uvicorn po zamknięciu ponawia przechwycony SIGTERM; jako KeyboardInterrupt przechodzi
    # przez `finally` w serve() (offline w MQTT, zamknięcie bazy) zamiast zabić proces
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(serve(settings))
    return 0


if __name__ == "__main__":
    sys.exit(main())
