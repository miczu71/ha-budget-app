"""Konfiguracja add-onu.

Produkcja: opcje użytkownika z `/data/options.json` (Supervisor). Dev: brak tego pliku →
zmienne `BUDGET_*` z `.env` (ścieżka w `BUDGET_ENV_FILE`) nadpisywane przez środowisko.
Ścieżki katalogów (`BUDGET_CONFIG_DIR`, `BUDGET_DATA_DIR`) i `BUDGET_EB_BASE_URL` zawsze
można nadpisać ze środowiska — nie są opcjami widocznymi w UI.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Mapping
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

from dotenv import dotenv_values
from pydantic import BaseModel, ConfigDict, Field, field_validator

DEFAULT_OPTIONS_PATH = "/data/options.json"
DEFAULT_EB_BASE_URL = "https://api.enablebanking.com"
_TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
_NOTIFY_RE = re.compile(r"^notify\.[a-z0-9_]+$")
_CALENDAR_RE = re.compile(r"^calendar\.[a-z0-9_]+$")
_STOCKS_PREFIX_RE = re.compile(r"^(sensor\.[a-z0-9_]+_)?$")
_ENV_PREFIX = "BUDGET_"


class SettingsError(Exception):
    """Błędna lub niekompletna konfiguracja — komunikat ma być czytelny dla użytkownika."""


class Settings(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")

    eb_application_id: str | None = None
    eb_private_key_file: str = "enablebanking.pem"
    eb_redirect_url: str | None = None
    eb_base_url: str = DEFAULT_EB_BASE_URL
    sync_times: tuple[str, ...] = ("06:30", "13:30", "21:30")
    currency: str = "PLN"
    month_start_day: int = Field(default=1, ge=1, le=28)
    consent_warning_days: int = Field(default=14, ge=1, le=60)
    forecast_buffer: int = Field(default=0, ge=0, le=1_000_000)  # zł; poniżej = ostrzeżenie M8
    # p.p.; push o zmianie wskaźnika kredytu w trakcie okresu (M41 E5b), 0 = wyłączony
    loan_rate_alert_pp: Decimal = Field(default=Decimal("0.1"), ge=0, le=5)
    log_level: Literal["debug", "info", "warning", "error"] = "info"
    notify_service: str | None = None  # alias osoby, np. notify.<osoba>
    summary_notify_service: str | None = None  # podsumowania M6; None = wyłączone
    alert_notify_service: str | None = None  # push o alertach wydatków (M39 E2); None = wyłączone
    calendar_entity: str | None = None  # encja Remote Calendar odświeżana po synchronizacji
    stocks_entity_prefix: str = ""  # prefiks encji akcji (M11), np. sensor.nokia_tracker_
    aspsp_name: str = "Bank Millennium"
    aspsp_names: tuple[str, ...] = ()  # M32: dodatkowe banki obok `aspsp_name`
    aspsp_country: str = "PL"
    ai_base_url: str | None = None  # router OpenAI-compatible (np. freellmapi); None = wyłączone
    ai_api_key: str | None = None
    ai_model: str = "gemini-3.1-flash-lite"
    ai_daily_calls: int = Field(default=20, ge=0, le=500)
    chat_daily_calls: int = Field(default=40, ge=0, le=500)  # czat M12, 2 wywołania na pytanie
    # oferty z blogów (M22 E3): jedno wywołanie na wpis
    invest_daily_calls: int = Field(default=10, ge=0, le=500)
    dev: bool = False  # tylko env: panel bez allowlisty Ingress (lokalne testy)
    config_dir: Path = Path("/config")
    data_dir: Path = Path("/data")
    share_dir: Path = Path("/share")  # M29: paragony z add-onu Lidl (`lidl/receipts.json`)
    source: Literal["options", "env"] = "options"

    @field_validator("sync_times", mode="before")
    @classmethod
    def _split_times(cls, value: Any) -> Any:
        if isinstance(value, str):
            return tuple(t.strip() for t in value.split(",") if t.strip())
        return value

    @field_validator("sync_times")
    @classmethod
    def _check_times(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        bad = [t for t in value if not _TIME_RE.match(t)]
        if bad:
            raise ValueError(f"nieprawidłowe godziny w sync_times (oczekiwane HH:MM): {bad}")
        return tuple(sorted(set(value)))

    @field_validator("aspsp_names", mode="before")
    @classmethod
    def _split_banks(cls, value: Any) -> Any:
        if isinstance(value, str):
            value = value.split(",")
        if isinstance(value, list | tuple):
            names = (str(v).strip() for v in value)
            return tuple(dict.fromkeys(n for n in names if n))  # bez pustych i duplikatów
        return value

    @field_validator("notify_service", "summary_notify_service", "alert_notify_service")
    @classmethod
    def _check_notify(cls, value: str | None) -> str | None:
        if value is not None and not _NOTIFY_RE.match(value):
            raise ValueError(f"oczekiwane notify.<nazwa>, a jest {value!r}")
        return value

    @field_validator("calendar_entity")
    @classmethod
    def _check_calendar(cls, value: str | None) -> str | None:
        if value is not None and not _CALENDAR_RE.match(value):
            raise ValueError(f"calendar_entity: oczekiwane calendar.<nazwa>, a jest {value!r}")
        return value

    @field_validator("stocks_entity_prefix")
    @classmethod
    def _check_stocks_prefix(cls, value: str) -> str:
        if not _STOCKS_PREFIX_RE.match(value):
            raise ValueError(f"stocks_entity_prefix: oczekiwane sensor.<nazwa>_, a jest {value!r}")
        return value

    @field_validator(
        "eb_application_id",
        "eb_redirect_url",
        "notify_service",
        "summary_notify_service",
        "alert_notify_service",
        "calendar_entity",
        "ai_base_url",
        "ai_api_key",
        mode="before",
    )
    @classmethod
    def _blank_is_none(cls, value: Any) -> Any:
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("ai_model", mode="before")
    @classmethod
    def _default_model(cls, value: Any) -> Any:
        if value is None or (isinstance(value, str) and not value.strip()):
            return "gemini-3.1-flash-lite"
        return value

    @field_validator("ai_base_url")
    @classmethod
    def _strip_slash(cls, value: str | None) -> str | None:
        return value.rstrip("/") if value else value

    @property
    def banks(self) -> tuple[str, ...]:
        """Banki do połączenia w panelu: `aspsp_name` (domyślny) i dodatkowe `aspsp_names`."""
        return tuple(dict.fromkeys((self.aspsp_name, *self.aspsp_names)))

    @property
    def ai_enabled(self) -> bool:
        return bool(self.ai_base_url)

    @property
    def lidl_receipts_path(self) -> Path:
        return self.share_dir / "lidl" / "receipts.json"

    @property
    def invoices_dir(self) -> Path:
        return self.share_dir / "faktury"

    @property
    def db_path(self) -> Path:
        return self.data_dir / "budget.db"

    @property
    def private_key_path(self) -> Path:
        path = Path(self.eb_private_key_file)
        return path if path.is_absolute() else self.config_dir / path


def _env_overrides(env: Mapping[str, str | None]) -> dict[str, Any]:
    fields = set(Settings.model_fields) - {"source"}
    out: dict[str, Any] = {}
    for key, value in env.items():
        if value is None or not key.startswith(_ENV_PREFIX):
            continue
        name = key.removeprefix(_ENV_PREFIX).lower()
        if name in fields:
            out[name] = value
    return out


def load_settings(env: Mapping[str, str] | None = None) -> Settings:
    """Wczytaj ustawienia; `env` domyślnie `os.environ` (parametr dla testów)."""
    env = os.environ if env is None else env
    options_path = Path(env.get("BUDGET_OPTIONS_PATH", DEFAULT_OPTIONS_PATH))

    data: dict[str, Any]
    if options_path.is_file():
        try:
            data = json.loads(options_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise SettingsError(f"{options_path}: niepoprawny JSON ({exc})") from exc
        data["source"] = "options"
        # Z env tylko ścieżki/URL — nie opcje użytkownika
        for name in ("config_dir", "data_dir", "share_dir", "eb_base_url", "dev"):
            if (value := env.get(_ENV_PREFIX + name.upper())) is not None:
                data[name] = value
    else:
        env_file = env.get("BUDGET_ENV_FILE", ".env")
        data = _env_overrides(dotenv_values(env_file)) if Path(env_file).is_file() else {}
        data.update(_env_overrides(env))
        data["source"] = "env"

    try:
        return Settings.model_validate(data)
    except ValueError as exc:
        raise SettingsError(f"niepoprawna konfiguracja: {exc}") from exc


def resolve_private_key_path(settings: Settings) -> Path:
    """Ścieżka do PEM klucza EB; czytelny błąd z instrukcją, gdy pliku brak (SPEC §8)."""
    path = settings.private_key_path
    if not path.is_file():
        raise SettingsError(
            f"Brak klucza prywatnego Enable Banking: {path}. Wygeneruj klucz "
            "(`python -m budget.cli keygen`) albo pobierz .pem z Control Panelu Enable Banking "
            f"i zapisz go jako '{settings.eb_private_key_file}' w katalogu konfiguracji add-onu "
            "(/addon_configs/<repo>_budget/). Nie wklejaj klucza do opcji add-onu."
        )
    return path
