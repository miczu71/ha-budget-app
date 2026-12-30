import logging
from collections.abc import Iterator

import pytest

from budget.logging_utils import mask_iban, redact, setup_logging

IBAN = "PL61109010140000071219812874"


@pytest.mark.parametrize(
    ("iban", "expected"),
    [
        (IBAN, "PL** **** … 2874"),
        ("PL61 1090 1014 0000 0712 1981 2874", "PL** **** … 2874"),
        (None, ""),
        ("", ""),
        ("PL12", "****"),
    ],
)
def test_mask_iban(iban: str | None, expected: str) -> None:
    assert mask_iban(iban) == expected


def test_redact_secrets() -> None:
    jwt = "eyJhbGciOiJSUzI1NiJ9.eyJpc3MiOiJ4In0.c2lnbmF0dXJl"
    text = (
        f"Authorization: Bearer abc.def.ghi url=https://x/cb?code=SECRET123&state=s1 "
        f"token {jwt} iban {IBAN}"
    )
    out = redact(text)
    assert "abc.def.ghi" not in out
    assert "SECRET123" not in out
    assert jwt not in out
    assert IBAN not in out
    assert "PL** **** … 2874" in out
    assert "state=s1" in out


def test_redact_ai_keys() -> None:
    out = redact("klucz freellmapi-0123456789abcdef0123 i sk-ant-api03-abcdefghijklmnop koniec")
    assert out == "klucz freellmapi-*** i sk-*** koniec"


@pytest.fixture
def root_logger() -> Iterator[None]:
    root = logging.getLogger()
    handlers, level = root.handlers[:], root.level
    yield
    root.handlers[:] = handlers
    root.setLevel(level)


@pytest.mark.usefixtures("root_logger")
def test_args_and_tracebacks_are_redacted(capsys: pytest.CaptureFixture[str]) -> None:
    setup_logging("debug")
    log = logging.getLogger("uvicorn.error")
    log.info("konto %s", IBAN)
    try:
        raise ValueError(f"przelew na {IBAN}")
    except ValueError:
        log.exception("Błąd żądania")
    err = capsys.readouterr().err
    assert "Traceback" in err and "2874" in err
    assert IBAN not in err


@pytest.mark.usefixtures("root_logger")
def test_websockets_never_logs_frames() -> None:
    """DEBUG w `websockets` wypisuje ramki, w tym początek i koniec tokenu."""
    setup_logging("debug")
    assert not logging.getLogger("websockets.client").isEnabledFor(logging.DEBUG)


@pytest.mark.usefixtures("root_logger")
def test_websockets_respects_higher_level() -> None:
    setup_logging("error")
    assert not logging.getLogger("websockets.client").isEnabledFor(logging.INFO)
